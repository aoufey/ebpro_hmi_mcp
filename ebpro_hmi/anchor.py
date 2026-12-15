"""锚点定位：不依赖对象边界，直接按"描述 CStringW"定位控件再前向解析。

为什么不用窗口表遍历：EBPro 的 wtk 复合控件（类型 0x44..0x75）没有长度前缀，
内部还会注册未知的 CObject 类，导致后续 MFC 类索引表漂移，任何"顺序遍历窗口"的
解析都会在中途错位。

本模块换一种思路——控件描述是 CStringW（FF FE FF + 长度 + UTF-16LE），在流中
几乎唯一；一旦锁定它的偏移，往前的 1 个字节就是控件类型码，往后的字段顺序完全
确定（设备名/地址/标签/上下限…），因此可以精确解析并记录每个字段的字节跨度，
不需要知道控件在哪里结束。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field as dc_field
from typing import Iterator

from .carchive import CArchiveError, Reader
from .container import ContainerInfo
from .fields import CODEC_CSTRINGW, CODEC_I32, CODEC_U8, Field
from .objects import (
    CBaseObjectData,
    CPartObject,
    FieldReader,
    PART_TYPE_NAMES,
    WtkPlcAddress,
)

CSTRINGW_MAGIC = b"\xff\xfe\xff"

# 允许作为控件类型的字节（CPartObject 的 part_type / CDrawObject 的 obj_type）
PART_TYPE_MIN = 0x14
PART_TYPE_MAX = 0x75


@dataclass
class Widget:
    """一个可编辑控件（按锚点解析出来的）。"""

    offset: int  # 控件类型字节偏移
    part_type: int
    description: str
    fields: dict[str, Field] = dc_field(default_factory=dict)
    slots: list = dc_field(default_factory=list)
    limits: tuple[float, float, float, float] | None = None
    data_format: int = 0
    int_digits: int = 0
    frac_digits: int = 0
    window_title: str = ""
    window_ordinal: int = -1
    parsed_fully: bool = False
    rect: tuple[int, int, int, int] | None = None
    labels: list[str] = dc_field(default_factory=list)
    state_colors: list[tuple[int, int]] = dc_field(default_factory=list)
    pic_guid: bytes = b""
    pic_index: int = 0
    state_count: int = 0
    end_offset: int = 0

    @property
    def type_name(self) -> str:
        return PART_TYPE_NAMES.get(self.part_type, f"类型0x{self.part_type:02X}")

    @property
    def tag_names(self) -> list[str]:
        return [s.tag_name for s in self.slots if s.tag_name]

    @property
    def primary_tag(self) -> str:
        for slot in self.slots[3:]:
            if slot.tag_name:
                return slot.tag_name
        for slot in self.slots:
            if slot.tag_name:
                return slot.tag_name
        return ""

    @property
    def addresses(self) -> list[str]:
        return [s.address_str for s in self.slots if s.address_str]


def iter_cstring_offsets(stream: bytes) -> Iterator[tuple[int, str]]:
    """枚举流中所有 CStringW 出现位置（偏移为 FF FE FF 的起点）。"""
    pos = stream.find(CSTRINGW_MAGIC)
    while pos >= 0:
        n = stream[pos + 3] if pos + 3 < len(stream) else 0
        if 0 < n < 0xFF:
            end = pos + 4 + n * 2
            if end <= len(stream):
                text = stream[pos + 4 : end].decode("utf-16-le", errors="ignore")
                yield pos, text
        pos = stream.find(CSTRINGW_MAGIC, pos + 1)


def _parse_part(
    stream: bytes, info: ContainerInfo, type_offset: int, *, include_static: bool = False
) -> CPartObject | None:
    """从类型字节处前向解析一个 CPartObject；解析到公共头+类型体即可。"""
    ar = Reader(stream, archive_version=info.archive_version)
    ar.is_cmt_model = True
    ar.pos = type_offset
    part = CPartObject()
    fr = FieldReader(ar, part.fields, "")
    try:
        part.read_from(fr, "")
        part.span = (type_offset, ar.pos)
    except (CArchiveError, IndexError, ValueError):
        # 允许在 base data / 尾段失败：公共头与类型体已经读完，字段跨度有效
        if "limits" not in part.type_params and part.part_type not in (
            0x15, 0x16, 0x17, 0x18, 0x19, 0x1A, 0x1B, 0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x21,
        ):
            return None
    has_addr = any(s.tag_name or (s.address_str and s.address_str != "0") for s in part.slots)
    has_base = part.base is not None
    if not part.description and not has_addr:
        if not (include_static and has_base):
            return None
        # Validate rect sanity for static objects (e.g. 0x15 Text)
        l, t, r, b = part.base.rect
        if not (-8192 <= l <= 16384 and -8192 <= t <= 16384 and r > l and b > t and r <= 16384 and b <= 16384):
            return None
    if not _is_meaningful(part.description):
        return None
    return part


def _is_meaningful(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code < 0x20 or 0xE000 <= code <= 0xF8FF:
            return False
        if not ch.isprintable():
            return False
    return True


def _looks_like_window_title(stream: bytes, info: ContainerInfo, title_off: int) -> bool:
    """title_off 处的 CStringW 是否像窗口标题（前面是 present=1，后面是尺寸+层头）。"""
    if title_off < 4:
        return False
    if int.from_bytes(stream[title_off - 4 : title_off], "little") != 1:
        return False
    n = stream[title_off + 3] if title_off + 3 < len(stream) else 0
    if not (0 < n < 0xFF):
        return False
    cur = title_off + 4 + n * 2
    if cur + 8 + 10 + 4 > len(stream):
        return False
    width = int.from_bytes(stream[cur : cur + 4], "little")
    height = int.from_bytes(stream[cur + 4 : cur + 8], "little")
    if not (1 <= width <= 8192 and 1 <= height <= 8192):
        return False
    cur += 18
    layer_count = int.from_bytes(stream[cur : cur + 4], "little")
    if not (1 <= layer_count <= 8):
        return False
    cur += 4
    if int.from_bytes(stream[cur : cur + 2], "little") > 0x0F:
        return False
    cur += 18
    name_len = int.from_bytes(stream[cur : cur + 2], "little")
    if name_len > 128 or cur + 2 + name_len + 4 > len(stream):
        return False
    try:
        stream[cur + 2 : cur + 2 + name_len].decode("utf-8")
    except UnicodeDecodeError:
        return False
    obj_count = int.from_bytes(stream[cur + 2 + name_len : cur + 6 + name_len], "little")
    return obj_count <= 2000


@dataclass
class WidgetIndex:
    widgets: list[Widget]
    windows: list[tuple[int, str]]  # (标题偏移, 标题)

    def in_window(self, ordinal: int) -> list[Widget]:
        return [w for w in self.widgets if w.window_ordinal == ordinal]


def build_index(stream: bytes, info: ContainerInfo) -> WidgetIndex:
    """全流程扫描：建立"控件锚点"与"窗口标题"两个索引。"""
    title_offsets: list[int] = []
    title_texts: dict[int, str] = {}
    widgets: list[Widget] = []
    seen: set[int] = set()

    for off, text in iter_cstring_offsets(stream):
        if _looks_like_window_title(stream, info, off):
            title_offsets.append(off)
            title_texts[off] = text
            continue
        if off < 1:
            continue
        part_type = stream[off - 1]
        if not (PART_TYPE_MIN <= part_type <= PART_TYPE_MAX):
            continue
        if off in seen:
            continue
        part = _parse_part(stream, info, off - 1)
        if part is None or part.description != text:
            continue
        if part.part_type != part_type:
            continue
        seen.add(off)
        widget = Widget(
            offset=off - 1,
            part_type=part.part_type,
            description=part.description,
            fields={f.path: f for f in part.fields},
            slots=part.slots,
            limits=part.type_params.get("limits"),
            data_format=part.type_params.get("data_format", 0),
            int_digits=part.type_params.get("int_digits", 0),
            frac_digits=part.type_params.get("frac_digits", 0),
            parsed_fully=bool(part.base.state_labels) or part.base.obj_type == part.part_type,
        )
        widgets.append(widget)

    widgets.sort(key=key_offset)
    titles = sorted(title_offsets)
    window_list = [(off, title_texts[off]) for off in titles]

    # 用"最近的窗口标题"给控件归属窗口
    import bisect

    for w in widgets:
        pos = bisect.bisect_left(titles, w.offset)
        if pos > 0:
            w.window_title = title_texts[titles[pos - 1]]
            w.window_ordinal = pos - 1
    return WidgetIndex(widgets=widgets, windows=window_list)


def key_offset(widget: Widget) -> int:
    return widget.offset


def locate_contains(
    stream: bytes, info: ContainerInfo, text: str, *, limit: int = 500
) -> list[Widget]:
    """按描述**子串**搜索控件（用于"A腔*1区腔内控制温度补偿输入"这类批量场景）。"""
    if not text:
        return []
    needle = text.encode("utf-16-le")
    found: list[Widget] = []
    seen: set[int] = set()
    pos = stream.find(needle)
    while pos >= 0 and len(found) < limit:
        magic = _find_magic_before(stream, pos, len(text))
        if magic is not None:
            count = stream[magic + 3]
            desc_start = magic + 4
            desc = stream[desc_start : desc_start + count * 2].decode("utf-16-le", errors="ignore")
            type_off = magic - 1
            if (
                type_off >= 0
                and text in desc
                and PART_TYPE_MIN <= stream[type_off] <= PART_TYPE_MAX
                and type_off not in seen
            ):
                part = _parse_part(stream, info, type_off)
                if part is not None and part.description == desc:
                    seen.add(type_off)
                    found.append(_make_widget(part, type_off, stream))
        pos = stream.find(needle, pos + 1)
    return found


def _find_magic_before(stream: bytes, pos: int, needle_chars: int, max_back: int = 400) -> int | None:
    """从命中点向前定位描述 CStringW 的起点（magic 位置）。"""
    for back in range(4, max_back + 1):
        magic = pos - back
        if magic < 0:
            break
        if stream[magic : magic + 3] != CSTRINGW_MAGIC:
            continue
        count = stream[magic + 3]
        if not (0 < count < 0xFF):
            continue
        # 描述总长必须覆盖到命中点之后
        if count * 2 < (pos - (magic + 4)) + needle_chars * 2:
            continue
        return magic
    return None


PLACEHOLDER_RE = re.compile(r"^#+\.#+$")


def _make_widget(part: CPartObject, offset: int, stream: bytes | None = None) -> Widget:
    fields = {f.path: f for f in part.fields}
    if stream is not None:
        # 数值控件的显示占位符（"###.#"）是控件内的 CStringW 状态标签文本，
        # 画面显示的位数由它决定，而不是 int_digits/frac_digits。
        fd = next((f for f in part.fields if f.path == "frac_digits"), None)
        if fd is not None:
            hi = min(len(stream), fd.start + 800)
            pos = stream.find(CSTRINGW_MAGIC, fd.start)
            idx = 0
            while 0 <= pos < hi:
                n = stream[pos + 3] if pos + 3 < len(stream) else 0
                if 0 < n < 0xFF:
                    text = stream[pos + 4 : pos + 4 + n * 2].decode("utf-16-le", errors="ignore")
                    if PLACEHOLDER_RE.match(text):
                        path = f"placeholder{idx}"
                        end = pos + 4 + n * 2
                        fields[path] = Field(path, pos, end, CODEC_CSTRINGW, text)
                        # 紧随其后的状态标签属性：字型名(CStringW) + 字号(u8) + lx/ly/tcol(i32×3) + 对齐(u8)
                        if stream[end : end + 3] == CSTRINGW_MAGIC:
                            fsize_len = stream[end + 3]
                            base = end + 4 + fsize_len * 2
                            if base + 14 <= len(stream):
                                fields[f"{path}.fsize"] = Field(
                                    f"{path}.fsize", base, base + 1, CODEC_U8, stream[base]
                                )
                                fields[f"{path}.lx"] = Field(
                                    f"{path}.lx", base + 1, base + 5, CODEC_I32,
                                    int.from_bytes(stream[base + 1 : base + 5], "little", signed=True),
                                )
                                fields[f"{path}.ly"] = Field(
                                    f"{path}.ly", base + 5, base + 9, CODEC_I32,
                                    int.from_bytes(stream[base + 5 : base + 9], "little", signed=True),
                                )
                                fields[f"{path}.align"] = Field(
                                    f"{path}.align", base + 13, base + 14, CODEC_U8, stream[base + 13]
                                )
                        idx += 1
                pos = stream.find(CSTRINGW_MAGIC, pos + 1)
    base = part.base
    return Widget(
        offset=offset,
        part_type=part.part_type,
        description=part.description,
        fields=fields,
        slots=part.slots,
        limits=part.type_params.get("limits"),
        data_format=part.type_params.get("data_format", 0),
        int_digits=part.type_params.get("int_digits", 0),
        frac_digits=part.type_params.get("frac_digits", 0),
        rect=base.rect if base is not None else None,
        labels=[sl.text for sl in base.state_labels] if base is not None else [],
        state_colors=list(base.state_colors) if base is not None else [],
        pic_guid=base.pic_guid if base is not None else b"",
        pic_index=base.pic_index if base is not None else 0,
        state_count=base.state_count if base is not None else 0,
        end_offset=part.span[1] if part.span[1] > offset else 0,
        parsed_fully=part.span[1] > offset,
    )


def _widget_at_text(
    stream: bytes, info: ContainerInfo, data_start: int, nchars: int
) -> Widget | None:
    """data_start 是 UTF-16 数据起点；校验 CStringW 头与控件类型字节后前向解析。"""
    count_off = data_start - 1
    if count_off < 3 or count_off >= len(stream):
        return None
    if stream[count_off] != nchars or nchars >= 0xFF:
        return None
    if stream[count_off - 3 : count_off] != CSTRINGW_MAGIC:
        return None
    type_off = count_off - 4
    if type_off < 0:
        return None
    part_type = stream[type_off]
    if not (PART_TYPE_MIN <= part_type <= PART_TYPE_MAX):
        return None
    part = _parse_part(stream, info, type_off)
    if part is None or part.part_type != part_type:
        return None
    expected = stream[data_start : data_start + nchars * 2].decode("utf-16-le", errors="ignore")
    if part.description != expected:
        return None
    return _make_widget(part, type_off, stream)


def parse_at(
    stream: bytes, info: ContainerInfo, type_offset: int, *, include_static: bool = False
) -> Widget | None:
    """按类型字节偏移重新解析一个控件（用于改后校验，不依赖描述文本）。"""
    part = _parse_part(stream, info, type_offset, include_static=include_static)
    return _make_widget(part, type_offset, stream) if part is not None else None


def find_windows(stream: bytes) -> list[tuple[int, str]]:
    """枚举所有窗口记录：返回 [(标题数据偏移, 标题)]，按偏移升序。"""
    out: list[tuple[int, str]] = []
    needle = b"\x01\x00\x00\x00\xff\xfe\xff"
    pos = stream.find(needle)
    while pos >= 0:
        off = pos + 4
        if _looks_like_window_title(stream, None, off):  # type: ignore[arg-type]
            n = stream[off + 3]
            text = stream[off + 4 : off + 4 + n * 2].decode("utf-16-le", errors="ignore")
            out.append((off + 4, text))
        pos = stream.find(needle, pos + 1)
    return out


def locate_in_range(
    stream: bytes,
    info: ContainerInfo,
    start: int,
    end: int,
    part_types: tuple[int, ...] | None = None,
    *,
    include_static: bool = False,
) -> list[Widget]:
    """在 [start, end) 字节区间内枚举控件（用于按窗口页面定位）。"""
    found: list[Widget] = []
    seen: set[int] = set()
    ver = info.archive_version
    slen = len(stream)
    pos = stream.find(CSTRINGW_MAGIC, start)
    while 0 <= pos < end:
        if pos >= 1 and pos + 4 <= slen:
            type_off = pos - 1
            part_type = stream[type_off]
            if (
                type_off not in seen
                and PART_TYPE_MIN <= part_type <= PART_TYPE_MAX
                and (part_types is None or part_type in part_types)
            ):
                # 快速预检，避免对字体名/普通文本等伪命中调用完整反序列化
                n = stream[pos + 3]
                desc_end = pos + 4 + n * 2 if n < 0xFF else -1
                ok = 0 < desc_end + 6 <= slen
                if ok and ver >= 0x1B0:
                    s1_len = stream[desc_end + 2] | (stream[desc_end + 3] << 8)
                    ok = stream[desc_end] <= 1 and stream[desc_end + 1] <= 16 and s1_len <= 256
                if ok:
                    part = _parse_part(stream, info, type_off, include_static=include_static)
                    if part is not None and part.part_type == part_type:
                        seen.add(type_off)
                        found.append(_make_widget(part, type_off, stream))
        pos = stream.find(CSTRINGW_MAGIC, pos + 1)
    return found


def locate_in_window(
    stream: bytes,
    info: ContainerInfo,
    title: str,
    part_types: tuple[int, ...] | None = None,
    *,
    include_static: bool = False,
    windows: list[tuple[int, str]] | None = None,
) -> list[Widget]:
    """按窗口标题定位该页内的控件；标题支持部分文字。"""
    if windows is None:
        windows = find_windows(stream)
    # 先尝试精确标题，避免 "xxx" 误命中 "xxx2"
    matches = [(i, off) for i, (off, text) in enumerate(windows) if text == title]
    if not matches:
        matches = [(i, off) for i, (off, text) in enumerate(windows) if title in text]
    if not matches:
        raise ValueError(f"没有标题包含 {title!r} 的窗口")
    if len(matches) > 1:
        names = [windows[i][1] for i, _ in matches]
        raise ValueError(f"标题 {title!r} 命中多个窗口: {names}")
    idx, start = matches[0]
    end = windows[idx + 1][0] if idx + 1 < len(windows) else len(stream)
    return locate_in_range(stream, info, start, end, part_types, include_static=include_static)


def locate_by_text(
    stream: bytes, info: ContainerInfo, text: str, *, limit: int = 200
) -> list[Widget]:
    """按描述文本直接搜索控件（字节级匹配，只解析命中的候选，速度与文件大小无关的量级）。"""
    if not text:
        return []
    needle = text.encode("utf-16-le")
    found: list[Widget] = []
    pos = stream.find(needle)
    while pos >= 0 and len(found) < limit:
        widget = _widget_at_text(stream, info, pos, len(text))
        if widget is not None:
            found.append(widget)
        pos = stream.find(needle, pos + 1)
    return found


def locate_by_tag(
    stream: bytes, info: ContainerInfo, tag: str, *, limit: int = 200
) -> list[Widget]:
    """按标签地址反查控件：先找到标签字符串，再向前找到所属控件的描述锚点。"""
    if not tag:
        return []
    needle = tag.encode("utf-16-le")
    found: list[Widget] = []
    seen: set[int] = set()
    pos = stream.find(needle)
    while pos >= 0 and len(found) < limit:
        desc_start = _find_preceding_description(stream, pos)
        if desc_start is not None:
            widget = _widget_at_text(stream, info, desc_start + 4, _desc_len(stream, desc_start))
            if widget is not None and tag in widget.tag_names and widget.offset not in seen:
                seen.add(widget.offset)
                found.append(widget)
        pos = stream.find(needle, pos + 1)
    return found


def _desc_len(stream: bytes, desc_start: int) -> int:
    return stream[desc_start + 3]


def _find_preceding_description(stream: bytes, pos: int, *, window: int = 4096) -> int | None:
    """从 pos 向前找最近的 CStringW 起点（控件描述总是紧跟在类型字节之后）。"""
    start = max(0, pos - window)
    idx = stream.rfind(CSTRINGW_MAGIC, start, pos)
    while idx >= 0:
        if idx + 3 < len(stream) and 0 < stream[idx + 3] < 0xFF:
            return idx
        idx = stream.rfind(CSTRINGW_MAGIC, start, idx)
    return None


def find(
    index: WidgetIndex,
    *,
    description: str | None = None,
    exact: bool = False,
    tag: str | None = None,
    address: str | None = None,
    part_type: int | None = None,
    window_ordinal: int | None = None,
    window_title: str | None = None,
) -> list[Widget]:
    out: list[Widget] = []
    for w in index.widgets:
        if description is not None:
            if (w.description != description) if exact else (description not in w.description):
                continue
        if tag is not None and tag not in w.tag_names:
            continue
        if address is not None and address not in w.addresses:
            continue
        if part_type is not None and w.part_type != part_type:
            continue
        if window_ordinal is not None and w.window_ordinal != window_ordinal:
            continue
        if window_title is not None and window_title not in w.window_title:
            continue
        out.append(w)
    return out


def parse_window_layer0(stream: bytes, title_data_off: int) -> tuple[int, int, int, int]:
    """解析窗口头与第 0 层头，返回 (layer_count, obj_count_off, obj_count, first_obj_off)。"""
    n = stream[title_data_off - 1]
    cur = title_data_off + n * 2 + 18  # width(4) + height(4) + attrs(10)
    layer_count = int.from_bytes(stream[cur : cur + 4], "little")
    cur += 4
    cur += 2 + 16  # layer_flags(2) + layer_guid(16)
    name_len = int.from_bytes(stream[cur : cur + 2], "little")
    cur += 2 + name_len
    obj_count_off = cur
    obj_count = int.from_bytes(stream[cur : cur + 4], "little")
    first_obj_off = cur + 4
    return layer_count, obj_count_off, obj_count, first_obj_off


_MFC_CLASS_REG_RE = re.compile(rb"\xff\xff.{2}(.{2})(C[A-Za-z0-9_]{3,40})", re.DOTALL)


def find_class_registrations_between(stream: bytes, start: int, end: int) -> list[tuple[int, str]]:
    """检查 [start, end) 区间内是否存在新的 MFC CRuntimeClass (0xFFFF) 首次登记。"""
    if end <= start:
        return []
    hits: list[tuple[int, str]] = []
    for m in _MFC_CLASS_REG_RE.finditer(stream[start:end]):
        nlen = int.from_bytes(m.group(1), "little")
        name = m.group(2)[:nlen]
        if len(name) == nlen and all(32 <= b < 127 for b in name):
            hits.append((start + m.start(), name.decode("ascii")))
    return hits

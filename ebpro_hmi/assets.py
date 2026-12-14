"""CMTP 内嵌资源解析：指示灯/按钮图片颜色识别 + 内嵌 TIA 标签库提取（零第三方依赖）。"""

from __future__ import annotations

import colorsys
import re
import struct
import zlib
from dataclasses import dataclass, field
from typing import Any


# --------------------------------------------------------------------------
# RGB -> 语义颜色名（支持黄=故障、绿/红=启动/运行等工控约定）
# --------------------------------------------------------------------------


def classify_rgb(r: int, g: int, b: int) -> str:
    """将 RGB(0..255) 归类为语义颜色名。"""
    h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
    h_deg = h * 360.0
    if v < 0.16:
        return "black"
    if s < 0.18:
        if v > 0.82:
            return "white"
        return "gray"
    if h_deg < 16 or h_deg >= 342:
        return "red"
    if h_deg < 40:
        return "orange"
    if h_deg < 72:
        return "yellow"
    if h_deg < 165:
        return "green"
    if h_deg < 205:
        return "cyan"
    if h_deg < 265:
        return "blue"
    return "purple"


def _dominant_color_from_rgba(pixels: list[tuple[int, int, int, int]]) -> dict[str, Any] | None:
    """从采样 RGBA 像素中提取主色（优先高饱和度有效色，其次中性色）。"""
    sat_buckets: dict[str, list[tuple[int, int, int]]] = {}
    neutral_buckets: dict[str, list[tuple[int, int, int]]] = {}
    total_opaque = 0

    for r, g, b, a in pixels:
        if a < 128:
            continue
        total_opaque += 1
        name = classify_rgb(r, g, b)
        if name in ("gray", "white", "black"):
            neutral_buckets.setdefault(name, []).append((r, g, b))
        else:
            sat_buckets.setdefault(name, []).append((r, g, b))

    if total_opaque == 0:
        return None

    # 如果有显著占比（>= 5%）的彩色像素，优先以彩色作为灯的主色（忽略灰色边框/高光）
    if sat_buckets:
        best_name, best_px = max(sat_buckets.items(), key=lambda kv: len(kv[1]))
        if len(best_px) >= max(3, int(total_opaque * 0.05)):
            ar = sum(p[0] for p in best_px) // len(best_px)
            ag = sum(p[1] for p in best_px) // len(best_px)
            ab = sum(p[2] for p in best_px) // len(best_px)
            return {"color": best_name, "hex": f"#{ar:02X}{ag:02X}{ab:02X}", "ratio": round(len(best_px) / total_opaque, 2)}

    best_name, best_px = max(neutral_buckets.items(), key=lambda kv: len(kv[1]))
    ar = sum(p[0] for p in best_px) // len(best_px)
    ag = sum(p[1] for p in best_px) // len(best_px)
    ab = sum(p[2] for p in best_px) // len(best_px)
    return {"color": best_name, "hex": f"#{ar:02X}{ag:02X}{ab:02X}", "ratio": round(len(best_px) / total_opaque, 2)}


# --------------------------------------------------------------------------
# 纯 Python PNG / BMP 解码（只做采样取色，跳过超大背景图避免耗时）
# --------------------------------------------------------------------------


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _sample_png(data: bytes) -> dict[str, Any] | None:
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    width = height = bit_depth = color_type = 0
    plte: list[tuple[int, int, int]] = []
    trns: bytes = b""
    idat_chunks: list[bytes] = []

    while pos + 12 <= len(data):
        length = struct.unpack_from(">I", data, pos)[0]
        ctype = data[pos + 4 : pos + 8]
        cdata = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR" and len(cdata) >= 13:
            width, height, bit_depth, color_type = struct.unpack_from(">IIBB", cdata, 0)
            if width == 0 or height == 0 or width * height > 400_000:
                # 跳过超大背景底图
                return {"color": "large_image", "hex": "", "size": [width, height]}
        elif ctype == b"PLTE":
            plte = [(cdata[i], cdata[i + 1], cdata[i + 2]) for i in range(0, len(cdata) - 2, 3)]
        elif ctype == b"tRNS":
            trns = cdata
        elif ctype == b"IDAT":
            idat_chunks.append(cdata)
        elif ctype == b"IEND":
            break

    if bit_depth != 8 or not idat_chunks:
        return None
    bpp_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    bpp = bpp_map.get(color_type)
    if bpp is None:
        return None
    try:
        raw = zlib.decompress(b"".join(idat_chunks))
    except zlib.error:
        return None

    stride = width * bpp
    if len(raw) < height * (stride + 1):
        return None

    prev = bytearray(stride)
    rows: list[bytes] = []
    idx = 0
    for _ in range(height):
        ftype = raw[idx]
        idx += 1
        cur = bytearray(raw[idx : idx + stride])
        idx += stride
        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                cur[i] = (cur[i] + cur[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                cur[i] = (cur[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                cur[i] = (cur[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                up = prev[i]
                ul = prev[i - bpp] if i >= bpp else 0
                cur[i] = (cur[i] + _paeth(left, up, ul)) & 0xFF
        rows.append(bytes(cur))
        prev = cur

    step_y = max(1, height // 24)
    step_x = max(1, width // 24)
    pixels: list[tuple[int, int, int, int]] = []
    for y in range(0, height, step_y):
        row = rows[y]
        for x in range(0, width, step_x):
            o = x * bpp
            if color_type == 6:
                pixels.append((row[o], row[o + 1], row[o + 2], row[o + 3]))
            elif color_type == 2:
                pixels.append((row[o], row[o + 1], row[o + 2], 255))
            elif color_type == 3:
                ci = row[o]
                if ci < len(plte):
                    r, g, b = plte[ci]
                    a = trns[ci] if ci < len(trns) else 255
                    pixels.append((r, g, b, a))
            elif color_type == 0:
                v = row[o]
                pixels.append((v, v, v, 255))
            elif color_type == 4:
                v = row[o]
                pixels.append((v, v, v, row[o + 1]))

    res = _dominant_color_from_rgba(pixels)
    if res is not None:
        res["size"] = [width, height]
    return res


def _sample_bmp(data: bytes) -> dict[str, Any] | None:
    if len(data) < 54 or data[:2] != b"BM":
        return None
    pixel_off = struct.unpack_from("<I", data, 10)[0]
    width, height = struct.unpack_from("<ii", data, 18)
    bpp = struct.unpack_from("<H", data, 28)[0]
    comp = struct.unpack_from("<I", data, 30)[0]
    height = abs(height)
    if comp != 0 or bpp not in (24, 32) or width <= 0 or height <= 0 or width * height > 400_000:
        return None
    bytes_pp = bpp // 8
    row_stride = ((width * bytes_pp + 3) // 4) * 4
    if pixel_off + row_stride * height > len(data):
        return None
    step_y = max(1, height // 24)
    step_x = max(1, width // 24)
    pixels: list[tuple[int, int, int, int]] = []
    for y in range(0, height, step_y):
        base = pixel_off + y * row_stride
        for x in range(0, width, step_x):
            o = base + x * bytes_pp
            b, g, r = data[o], data[o + 1], data[o + 2]
            a = data[o + 3] if bytes_pp == 4 else 255
            pixels.append((r, g, b, a))
    res = _dominant_color_from_rgba(pixels)
    if res is not None:
        res["size"] = [width, height]
    return res


def sample_image_color(data: bytes) -> dict[str, Any] | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return _sample_png(data)
    if data[:2] == b"BM":
        return _sample_bmp(data)
    return None


# --------------------------------------------------------------------------
# 图片库 GUID -> 各状态颜色解析器
# --------------------------------------------------------------------------


class PictureColorResolver:
    """解析 CMTP 图片组 GUID -> 各状态 PNG/BMP 主色（带缓存）。"""

    def __init__(self, stream: bytes, first_window_offset: int | None = None) -> None:
        self.stream = stream
        self.head_limit = first_window_offset if first_window_offset is not None else len(stream)
        self._group_cache: dict[bytes, dict[str, Any] | None] = {}
        self._img_color_cache: dict[bytes, dict[str, Any] | None] = {}

    def _find_group_entry(self, pic_guid: bytes) -> tuple[str, list[bytes]] | None:
        """在流头部查找图片组记录：[16B group_guid][01 04 01 00][u16 name_len][name][u32 state_count]..."""
        if not pic_guid or pic_guid == b"\x00" * 16:
            return None
        s = self.stream
        marker = pic_guid + b"\x01\x04\x01\x00"
        pos = s.find(marker, 0, self.head_limit)
        if pos < 0:
            return None
        cur = pos + len(marker)
        if cur + 2 > self.head_limit:
            return None
        name_len = struct.unpack_from("<H", s, cur)[0]
        cur += 2
        if name_len > 256 or cur + name_len + 4 > self.head_limit:
            return None
        name = s[cur : cur + name_len].decode("utf-8", errors="ignore")
        cur += name_len
        state_count = struct.unpack_from("<I", s, cur)[0]
        cur += 4
        if not (1 <= state_count <= 256):
            return None
        state_guids: list[bytes] = []
        # 每个状态条目格式: [02 04 01 00 01 00][16B image_guid][12B tail]
        for _ in range(min(state_count, 16)):
            if cur + 6 + 16 + 12 > self.head_limit:
                break
            if s[cur : cur + 4] != b"\x02\x04\x01\x00":
                break
            img_guid = s[cur + 6 : cur + 22]
            state_guids.append(img_guid)
            cur += 34
        return name, state_guids

    def _resolve_image_color(self, img_guid: bytes) -> dict[str, Any] | None:
        if img_guid in self._img_color_cache:
            return self._img_color_cache[img_guid]
        if not img_guid or img_guid == b"\x00" * 16:
            self._img_color_cache[img_guid] = None
            return None
        s = self.stream
        pos = s.find(img_guid, 0, self.head_limit)
        result = None
        while 0 <= pos < self.head_limit:
            if pos + 28 <= self.head_limit:
                size = struct.unpack_from("<I", s, pos + 16)[0]
                sig = s[pos + 20 : pos + 28]
                if 32 <= size <= 20_000_000 and (sig == b"\x89PNG\r\n\x1a\n" or sig[:2] == b"BM"):
                    img_bytes = s[pos + 20 : pos + 20 + size]
                    result = sample_image_color(img_bytes)
                    break
            pos = s.find(img_guid, pos + 1, self.head_limit)
        self._img_color_cache[img_guid] = result
        return result

    def resolve(self, pic_guid: bytes, state_colors: list[tuple[int, int]] | None = None) -> dict[str, Any] | None:
        if pic_guid and pic_guid != b"\x00" * 16:
            if pic_guid not in self._group_cache:
                entry = self._find_group_entry(pic_guid)
                if entry is None:
                    self._group_cache[pic_guid] = None
                else:
                    name, guids = entry
                    states: list[dict[str, Any]] = []
                    for i, g in enumerate(guids):
                        col = self._resolve_image_color(g)
                        states.append({"state": i, **(col or {"color": "unknown", "hex": ""})})
                    self._group_cache[pic_guid] = {"picture": name, "states": states}
            cached = self._group_cache[pic_guid]
            if cached is not None:
                return cached

        # 回退：使用矢量图元自带的 state_colors (COLORREF BGR)
        if state_colors:
            states = []
            for i, (bg, _fg) in enumerate(state_colors):
                r, g, b = bg & 0xFF, (bg >> 8) & 0xFF, (bg >> 16) & 0xFF
                states.append({"state": i, "color": classify_rgb(r, g, b), "hex": f"#{r:02X}{g:02X}{b:02X}"})
            return {"picture": None, "states": states}
        return None


# --------------------------------------------------------------------------
# 内嵌 TIA 标签库 / UDT / DB 提取
# --------------------------------------------------------------------------


@dataclass
class EmbeddedTagEntry:
    device: str
    container_type: str  # "UDT" | "DB"
    container_name: str
    member_name: str
    data_type: str
    comment: str = ""


_TYPE_RE = re.compile(
    r"^(BOOL|BYTE|WORD|DWORD|INT|DINT|UINT|UDINT|SINT|USINT|REAL|LREAL|STRING|WSTRING|TIME|CHAR|DATE|TOD|S5TIME|STRUCT|ARRAY)(\[\d+(?:,\d+)*\])?$",
    re.IGNORECASE,
)


def extract_embedded_tia_tags(stream: bytes, last_window_offset: int = 0) -> dict[str, Any]:
    """从 CMTP 尾部设备区提取已导入的 TIA UDT 与 DB 标签结构。"""
    # 定位尾部 PLC 设备与标签定义区（跳过窗口数据，从最后一个窗口后的 "Local HMI" 或 "UDTs" 附近开始）
    search_start = max(0, last_window_offset)
    udt_marker = stream.find(b"\x04UDTs", search_start)
    plc_marker = stream.find("Siemens S7-".encode("utf-16-le"), search_start)
    if udt_marker >= 0:
        start = max(search_start, udt_marker - 1024)
    elif plc_marker >= 0:
        start = max(search_start, plc_marker - 256)
    else:
        start = search_start
    tail = stream[start:]

    # 提取尾部 PLC 设备名
    devices: list[str] = []
    pos = 0
    while True:
        p = tail.find(b"\xff\xfe\xff", pos)
        if p < 0 or p + 4 > len(tail):
            break
        n = tail[p + 3]
        if 1 <= n < 64 and p + 4 + n * 2 <= len(tail):
            txt = tail[p + 4 : p + 4 + n * 2].decode("utf-16-le", errors="ignore")
            if (
                any(k in txt for k in ("Siemens", "Local HMI", "Modbus", "Omron", "Mitsubishi", "Codesys"))
                and "." not in txt
                and txt not in devices
                and txt.isprintable()
            ):
                devices.append(txt)
        pos = p + 1

    # 提取尾部所有 UTF-8 字段：u8 长度前缀 + ASCII/UTF-8 文本（TIA 标签树标准序列化格式）
    tokens: list[tuple[int, str]] = []
    i = 0
    tlen = len(tail)
    while i < tlen - 4:
        ln = tail[i]
        if 2 <= ln <= 120 and i + 1 + ln <= tlen:
            chunk = tail[i + 1 : i + 1 + ln]
            # 校验是否为合法 UTF-8 且不含控制字符
            if all(b >= 0x20 or b in (9, 10, 13) for b in chunk):
                try:
                    s_val = chunk.decode("utf-8")
                    if s_val.isprintable() and any(ch.isalpha() for ch in s_val):
                        tokens.append((start + i, s_val))
                        i += 1 + ln
                        continue
                except UnicodeDecodeError:
                    pass
        i += 1

    # 归组为 UDT / DB 容器与成员
    udts: dict[str, list[dict[str, str]]] = {}
    blocks: dict[str, list[dict[str, str]]] = {}
    current_kind = ""
    current_name = ""

    idx = 0
    while idx < len(tokens):
        off, tok = tokens[idx]
        if tok == "UDTs":
            current_kind = "UDT"
            idx += 1
            continue
        if tok == "Blocks":
            current_kind = "DB"
            idx += 1
            continue

        # 检测成员三元组: (member_name, data_type[, comment])，距离通常在 60 字节内
        if idx + 1 < len(tokens):
            off2, tok2 = tokens[idx + 1]
            if 0 < off2 - off <= 64 and _TYPE_RE.match(tok2):
                comment = ""
                step = 2
                if idx + 2 < len(tokens):
                    off3, tok3 = tokens[idx + 2]
                    # 注释紧跟在类型后面，且自身不是下一个成员名（即下一个 token 不是类型）
                    next_is_type = (idx + 3 < len(tokens)) and _TYPE_RE.match(tokens[idx + 3][1]) is not None
                    if 0 < off3 - off2 <= 64 and not next_is_type and not _TYPE_RE.match(tok3) and tok3 not in ("UDTs", "Blocks"):
                        comment = tok3
                        step = 3
                target = udts if current_kind == "UDT" else blocks
                cname = current_name or "Unnamed"
                target.setdefault(cname, []).append({
                    "name": tok,
                    "data_type": tok2,
                    **({"comment": comment} if comment else {}),
                })
                idx += step
                continue

        # 容器名检测（如 UDT_MT_S / UDT514_Device / .Blocks.00_HMI.DB_HMI_IO_Window）
        if tok.startswith("UDT") or tok.startswith("udt"):
            current_kind = "UDT"
            current_name = tok
        elif ".Blocks." in tok or tok.startswith("DB_") or tok.startswith("DB"):
            current_kind = "DB"
            current_name = tok.split(".")[-1]
        idx += 1

    return {
        "devices": devices,
        "udts": udts,
        "blocks": blocks,
        "udt_count": len(udts),
        "block_count": len(blocks),
        "total_members": sum(len(v) for v in udts.values()) + sum(len(v) for v in blocks.values()),
    }

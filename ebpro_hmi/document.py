"""工程文档：按需定位控件 → 记录字段跨度改写 → 保存并自校验。

保存闸门：
    1. 未修改时，重新打包必须与原始文件逐字节一致；
    2. 有修改时，只替换登记过的字段跨度，其余字节原样保留；
    3. 写盘前用新流重新定位被改控件，逐字段比对必须等于期望值。
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field as dc_field
from typing import Any, Iterable

from . import anchor, container, mfc_reloc
from .anchor import Widget
from .fields import Field, apply_patches

CLONEABLE_PART_TYPES = frozenset({
    0x15,  # 文字
    0x17,  # 位状态指示灯
    0x18,  # 字状态指示灯
    0x19,  # 位状态切换开关
    0x1A,  # 字状态设定
    0x1B,  # 交替型切换开关
    0x1C,  # 多状态切换开关
    0x1D,  # 数值输入
    0x1E,  # 数值显示
    0x1F,  # ASCII 输入
    0x20,  # ASCII 显示
    0x21,  # 功能键
})


class DocumentError(ValueError):
    pass


@dataclass
class _Edit:
    description: str
    address: str = ""
    fields: dict[str, tuple[Field, Any]] = dc_field(default_factory=dict)


@dataclass
class Document:
    raw: bytes
    info: container.ContainerInfo
    stream: bytes
    edits: dict[int, _Edit] = dc_field(default_factory=dict)
    _windows_cache: list[tuple[int, str]] | None = None
    _dirty: bool = False
    _committed_widgets: int = 0
    _committed_fields: int = 0

    def list_windows(self) -> list[tuple[int, str]]:
        if self._windows_cache is None:
            self._windows_cache = anchor.find_windows(self.stream)
        return self._windows_cache

    # ---- 加载 ----

    @classmethod
    def load(cls, path: str) -> "Document":
        with open(path, "rb") as f:
            raw = f.read()
        stream, info = container.unpack(raw)
        return cls(raw=raw, info=info, stream=stream)

    # ---- 定位 ----

    def locate(
        self,
        *,
        description: str | None = None,
        tag: str | None = None,
        limit: int = 500,
    ) -> list[Widget]:
        """描述支持部分文字（子串），按字节搜索命中，不会全量扫描。"""
        if description:
            return anchor.locate_contains(self.stream, self.info, description, limit=limit)
        if tag:
            return anchor.locate_by_tag(self.stream, self.info, tag, limit=limit)
        raise DocumentError("需要 description 或 tag 之一")

    def locate_window(
        self,
        title: str,
        *,
        part_types: tuple[int, ...] | None = None,
        include_static: bool = False,
    ) -> list[Widget]:
        """按窗口标题定位该页内的控件（用于控件没有描述的场景）。"""
        return anchor.locate_in_window(
            self.stream,
            self.info,
            title,
            part_types,
            include_static=include_static,
            windows=self.list_windows(),
        )

    def locate_offset(self, offset: int, *, include_static: bool = True) -> Widget:
        """按类型字节偏移直接解析控件。"""
        w = anchor.parse_at(self.stream, self.info, offset, include_static=include_static)
        if w is None:
            raise DocumentError(f"无法在偏移 0x{offset:X} 解析控件")
        return w

    # ---- 改写 ----

    def set(self, widget: Widget, name: str, value: Any) -> None:
        if name not in widget.fields:
            raise DocumentError(f"控件没有字段 {name!r}，可用: {sorted(widget.fields)}")
        field = widget.fields[name]
        field.encode(value)  # 立即校验编码
        edit = self.edits.setdefault(
            widget.offset,
            _Edit(widget.description, widget.addresses[0] if widget.addresses else ""),
        )
        edit.fields[name] = (field, value)

    def set_tag(self, widget: Widget, slot: int, tag: str) -> None:
        self.set(widget, f"slot{slot}.tag", tag)

    def set_limits(self, widget: Widget, limits: Iterable[float]) -> None:
        values = tuple(float(v) for v in limits)
        if len(values) != 4:
            raise DocumentError("范围上下限需要 4 个值: 设备下限, 设备上限, 输入下限, 输入上限")
        self.set(widget, "limits", values)

    def set_description(self, widget: Widget, text: str) -> None:
        self.set(widget, "description", text)

    def _current_val(self, widget: Widget, name: str) -> Any:
        edit = self.edits.get(widget.offset)
        if edit is not None and name in edit.fields:
            return edit.fields[name][1]
        return widget.fields[name].value

    def set_text(
        self,
        widget: Widget,
        *,
        text: str | None = None,
        labels: list[str] | None = None,
    ) -> list[str]:
        """修改控件显示文字（文本框 0x15 或按钮/开关/指示灯的状态文字）。"""
        label_keys = sorted(
            [k for k in widget.fields if k.startswith("label") and k[5:].isdigit()],
            key=lambda k: int(k[5:]),
        )
        if not label_keys:
            raise DocumentError(f"控件 0x{widget.offset:X} ({widget.type_name}) 没有可编辑的文字字段")
        changed: list[str] = []
        if labels is not None:
            for idx, val in enumerate(labels):
                key = f"label{idx}"
                if key not in widget.fields:
                    raise DocumentError(f"控件 0x{widget.offset:X} 没有字段 {key}（共 {len(label_keys)} 个状态标签）")
                self.set(widget, key, str(val))
                changed.append(f"{key}={val!r}")
        elif text is not None:
            if widget.part_type == 0x15 or len(label_keys) == 1:
                self.set(widget, label_keys[0], str(text))
                changed.append(f"{label_keys[0]}={text!r}")
            else:
                non_empty = [k for k in label_keys if str(self._current_val(widget, k)).strip()]
                targets = non_empty if non_empty else [label_keys[0]]
                for key in targets:
                    self.set(widget, key, str(text))
                    changed.append(f"{key}={text!r}")
        return changed

    def move_widget(self, widget: Widget, dx: int, dy: int) -> list[str]:
        """平移控件 (dx, dy)，自动联动平移所有 label*.lx/ly 与 placeholder*.lx/ly。"""
        if dx == 0 and dy == 0:
            return []
        for req in ("rect.left", "rect.top", "rect.right", "rect.bottom"):
            if req not in widget.fields:
                raise DocumentError(f"控件 0x{widget.offset:X} 缺少坐标字段 {req}")
        new_l = int(self._current_val(widget, "rect.left")) + dx
        new_t = int(self._current_val(widget, "rect.top")) + dy
        new_r = int(self._current_val(widget, "rect.right")) + dx
        new_b = int(self._current_val(widget, "rect.bottom")) + dy
        self.set(widget, "rect.left", new_l)
        self.set(widget, "rect.top", new_t)
        self.set(widget, "rect.right", new_r)
        self.set(widget, "rect.bottom", new_b)

        for key in widget.fields:
            if (key.startswith("label") or key.startswith("placeholder")) and key.endswith(".lx"):
                self.set(widget, key, int(self._current_val(widget, key)) + dx)
            elif (key.startswith("label") or key.startswith("placeholder")) and key.endswith(".ly"):
                self.set(widget, key, int(self._current_val(widget, key)) + dy)
        return [f"rect=({new_l},{new_t},{new_r},{new_b})"]

    def set_widget_rect(
        self,
        widget: Widget,
        *,
        left: int | None = None,
        top: int | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> list[str]:
        """设置控件位置与尺寸，文字坐标自动跟随平移/居中调整。"""
        for req in ("rect.left", "rect.top", "rect.right", "rect.bottom"):
            if req not in widget.fields:
                raise DocumentError(f"控件 0x{widget.offset:X} 缺少坐标字段 {req}")
        cur_l = int(self._current_val(widget, "rect.left"))
        cur_t = int(self._current_val(widget, "rect.top"))
        cur_r = int(self._current_val(widget, "rect.right"))
        cur_b = int(self._current_val(widget, "rect.bottom"))
        cur_w = cur_r - cur_l
        cur_h = cur_b - cur_t

        new_l = cur_l if left is None else int(left)
        new_t = cur_t if top is None else int(top)
        new_w = cur_w if width is None else int(width)
        new_h = cur_h if height is None else int(height)
        if new_w <= 0 or new_h <= 0:
            raise DocumentError(f"无效宽高: width={new_w}, height={new_h}")
        new_r = new_l + new_w
        new_b = new_t + new_h

        dx = new_l - cur_l
        dy = new_t - cur_t
        self.set(widget, "rect.left", new_l)
        self.set(widget, "rect.top", new_t)
        self.set(widget, "rect.right", new_r)
        self.set(widget, "rect.bottom", new_b)

        for key in widget.fields:
            if (key.startswith("label") or key.startswith("placeholder")) and key.endswith(".lx"):
                self.set(widget, key, int(self._current_val(widget, key)) + dx)
            elif (key.startswith("label") or key.startswith("placeholder")) and key.endswith(".ly"):
                self.set(widget, key, int(self._current_val(widget, key)) + dy)
        return [f"rect=({new_l},{new_t},{new_r},{new_b})"]

    def commit_in_memory(self) -> None:
        """将当前挂起的字段修改应用并回读校验到内存流中（供结构性操作前调用）。"""
        if not self.edits:
            return
        new_stream = self.build_stream()
        self._verify(new_stream)
        self._committed_widgets += len(self.edits)
        self._committed_fields += sum(len(e.fields) for e in self.edits.values())
        self.stream = new_stream
        self.edits.clear()
        self._windows_cache = None
        self._dirty = True

    def _resolve_window(self, title: str) -> tuple[int, int, str]:
        wins = self.list_windows()
        matches = [(i, off, t) for i, (off, t) in enumerate(wins) if t == title]
        if not matches:
            matches = [(i, off, t) for i, (off, t) in enumerate(wins) if title in t]
        if not matches:
            raise DocumentError(f"找不到窗口: {title!r}")
        if len(matches) > 1:
            names = [t for _, _, t in matches[:6]]
            raise DocumentError(f"窗口关键字 {title!r} 匹配到多个窗口: {names}，请给更精确的标题")
        return matches[0]

    def move_widgets_to_window(self, offsets: list[int], target_window: str) -> dict[str, Any]:
        """将指定控件从原窗口无损迁移到目标窗口（如预留的备用/回收窗口）。

        保持全工程 MFC m_pLoadArray 对象总数绝对不变：原窗口 obj_count - k，目标窗口 obj_count + k。
        """
        if not offsets:
            raise DocumentError("offsets 不能为空")
        # 若此前有变长字段修改尚未刷入流，先按字段位移修正传入的旧偏移，再刷入内存流
        if self.edits:
            raw_patches = self.patches()
            adjusted: list[int] = []
            for o in offsets:
                off_i = int(o)
                shift = sum(len(data) - (end - start) for start, end, data in raw_patches if end <= off_i)
                adjusted.append(off_i + shift)
            offsets = adjusted
            self.commit_in_memory()

        wins = self.list_windows()
        dst_idx, dst_off, dst_title = self._resolve_window(target_window)
        dst_lcnt, dst_ocnt_off, dst_ocnt, dst_first_obj = anchor.parse_window_layer0(self.stream, dst_off)
        if dst_lcnt != 1:
            raise DocumentError(f"目标窗口 {dst_title!r} 有 {dst_lcnt} 个图层，当前仅支持单图层窗口")

        # 确定目标窗口插入点：若有 0x2D 窗口背景对象则插在其后，否则插在 obj_count 之后
        dst_insert_pos = dst_first_obj
        if dst_ocnt > 0 and dst_first_obj + 3 <= len(self.stream):
            tag0 = struct.unpack_from("<H", self.stream, dst_first_obj)[0]
            if (tag0 & 0x8000) and tag0 != 0xFFFF and self.stream[dst_first_obj + 2] == 0x2D:
                bg = anchor.parse_at(self.stream, self.info, dst_first_obj + 2, include_static=True)
                if bg is not None and bg.parsed_fully and bg.end_offset > dst_first_obj + 2:
                    dst_insert_pos = bg.end_offset

        # 校验所有待移动控件的归属窗口与精确字节边界
        unique_offsets = sorted(set(int(o) for o in offsets))
        items_by_src: dict[int, list[tuple[int, int, Widget]]] = {}  # src_win_idx -> [(start, end, widget)]
        for off in unique_offsets:
            if off < 2 or off >= len(self.stream):
                raise DocumentError(f"控件偏移越界: 0x{off:X}")
            tag = struct.unpack_from("<H", self.stream, off - 2)[0]
            if tag == 0xFFFF or not (tag & 0x8000):
                raise DocumentError(f"控件 0x{off:X} 前置 MFC 标签异常 (0x{tag:04X})，拒绝移动以保护类索引表")
            w = anchor.parse_at(self.stream, self.info, off, include_static=True)
            if w is None or not w.parsed_fully or w.end_offset <= off:
                raise DocumentError(f"控件 0x{off:X} 无法完整解析尾部边界，拒绝移动")
            if w.part_type == 0x2D:
                raise DocumentError(f"不能移动窗口背景控件 (0x{off:X})")

            # 查找控件所属窗口
            src_idx = -1
            for i, (wo, _wt) in enumerate(wins):
                if wo <= off:
                    src_idx = i
                else:
                    break
            if src_idx < 0:
                raise DocumentError(f"控件 0x{off:X} 不属于任何窗口")
            if src_idx == dst_idx:
                raise DocumentError(f"控件 0x{off:X} 已经在目标窗口 {dst_title!r} 中")

            # 校验尾部紧接下一个合法对象标签或窗口边界
            nxt_win_present = (wins[src_idx + 1][0] - 8) if src_idx + 1 < len(wins) else len(self.stream)
            if w.end_offset > nxt_win_present:
                raise DocumentError(f"控件 0x{off:X} 结束偏移超出窗口范围")
            if w.end_offset < nxt_win_present:
                nxt_tag = struct.unpack_from("<H", self.stream, w.end_offset)[0]
                is_empty_slot = self.stream[w.end_offset : w.end_offset + 4] == b"\x00\x00\x00\x00"
                if nxt_tag != 0xFFFF and not (nxt_tag & 0x8000) and not is_empty_slot:
                    raise DocumentError(
                        f"控件 0x{off:X} 尾部 0x{w.end_offset:X} 后紧接非对象标签 0x{nxt_tag:04X}，拒绝移动"
                    )

            items_by_src.setdefault(src_idx, []).append((off - 2, w.end_offset, w))

        # 检查每个源窗口与目标窗口之间是否存在新的 MFC 类登记 (0xFFFF)
        patches: list[tuple[int, int, bytes]] = []
        moved_blobs: list[bytes] = []
        moved_summary: list[dict[str, Any]] = []
        src_before_counts: dict[int, tuple[str, int]] = {}

        for src_idx, group in items_by_src.items():
            src_off, src_title = wins[src_idx]
            src_lcnt, src_ocnt_off, src_ocnt, _ = anchor.parse_window_layer0(self.stream, src_off)
            if src_lcnt != 1:
                raise DocumentError(f"源窗口 {src_title!r} 有 {src_lcnt} 个图层，当前仅支持单图层窗口")
            if len(group) > src_ocnt:
                raise DocumentError(f"源窗口 {src_title!r} 对象数异常 ({src_ocnt} < {len(group)})")

            lo_off = min(src_off, dst_off)
            hi_off = max(src_off, dst_off)
            # 区间延伸到较后窗口的末尾前（只需检查两窗口起点之间是否夹有 0xFFFF 类首次注册）
            regs = anchor.find_class_registrations_between(self.stream, lo_off, hi_off)
            if regs:
                reg_names = [f"{name}@0x{o:X}" for o, name in regs[:4]]
                raise DocumentError(
                    f"源窗口 {src_title!r} 与目标窗口 {dst_title!r} 之间存在 MFC 类首次注册 ({reg_names})，"
                    f"跨区移动会改变类索引；请选用与源窗口同侧的预留窗口。"
                )

            # 源窗口 obj_count - k
            patches.append((src_ocnt_off, src_ocnt_off + 4, struct.pack("<I", src_ocnt - len(group))))
            src_before_counts[src_idx] = (src_title, src_ocnt)
            for s, e, w in group:
                patches.append((s, e, b""))
                moved_blobs.append(self.stream[s:e])
                moved_summary.append({
                    "old_offset": hex(w.offset),
                    "from_window": src_title,
                    "part_type": f"0x{w.part_type:02X}",
                    "type_name": w.type_name,
                    "description": w.description,
                    "labels": [t for t in w.labels if t and t.strip()],
                    "bytes": e - s,
                })

        # 目标窗口 obj_count + k，并在 dst_insert_pos 插入迁移过来的控件字节块
        total_moved = len(moved_blobs)
        patches.append((dst_ocnt_off, dst_ocnt_off + 4, struct.pack("<I", dst_ocnt + total_moved)))
        patches.append((dst_insert_pos, dst_insert_pos, b"".join(moved_blobs)))

        new_stream = apply_patches(self.stream, patches)

        # 回读校验：源/目标窗口对象数与窗口列表完整无误
        new_wins = anchor.find_windows(new_stream)
        if len(new_wins) != len(wins):
            raise DocumentError(f"迁移后窗口数量变化 ({len(wins)} -> {len(new_wins)})，已中止")
        _, _, new_dst_ocnt, _ = anchor.parse_window_layer0(new_stream, new_wins[dst_idx][0])
        if new_dst_ocnt != dst_ocnt + total_moved:
            raise DocumentError("迁移后目标窗口 obj_count 校验失败")
        for src_idx, (src_title, old_ocnt) in src_before_counts.items():
            _, _, new_src_ocnt, _ = anchor.parse_window_layer0(new_stream, new_wins[src_idx][0])
            if new_src_ocnt != old_ocnt - len(items_by_src[src_idx]):
                raise DocumentError(f"迁移后源窗口 {src_title!r} obj_count 校验失败")

        self.stream = new_stream
        self._windows_cache = new_wins
        self._dirty = True
        self._committed_widgets += total_moved
        return {
            "moved_count": total_moved,
            "target_window": dst_title,
            "target_obj_count_before": dst_ocnt,
            "target_obj_count_after": new_dst_ocnt,
            "moved": moved_summary,
            "note": "窗口内控件偏移已更新，如需继续编辑请重新调用 hmi_inspect_window 获取最新 offset。",
        }

    def _window_index_for_offset(self, wins: list[tuple[int, str]], offset: int) -> int:
        idx = -1
        for i, (wo, _wt) in enumerate(wins):
            if wo <= offset:
                idx = i
            else:
                break
        return idx

    def _find_window_insert_pos(
        self,
        wins: list[tuple[int, str]],
        dst_idx: int,
        dst_ocnt: int,
        dst_first_obj: int,
    ) -> int:
        """确定目标窗口图层 0 的安全插入点：优先插在最后一个可完整解析控件之后（保持顶层 Z 序）。"""
        dst_off = wins[dst_idx][0]
        dst_end = (wins[dst_idx + 1][0] - 8) if dst_idx + 1 < len(wins) else len(self.stream)

        # 扫描目标窗口内的已知控件，找最靠后且尾部边界合法的控件作为插入锚点
        existing = anchor.locate_in_range(self.stream, self.info, dst_off, dst_end, include_static=True)
        for w in reversed(existing):
            if not w.parsed_fully or w.end_offset <= w.offset or w.end_offset > dst_end:
                continue
            if w.end_offset == dst_end:
                return w.end_offset
            nxt_tag = struct.unpack_from("<H", self.stream, w.end_offset)[0]
            is_empty_slot = self.stream[w.end_offset : w.end_offset + 4] == b"\x00\x00\x00\x00"
            if nxt_tag == 0xFFFF or (nxt_tag & 0x8000) or is_empty_slot:
                return w.end_offset

        # 空窗口或仅含背景时：若有 0x2D 窗口背景则插在其后，否则插在 obj_count 之后
        dst_insert_pos = dst_first_obj
        if dst_ocnt > 0 and dst_first_obj + 3 <= len(self.stream):
            tag0 = struct.unpack_from("<H", self.stream, dst_first_obj)[0]
            if (tag0 & 0x8000) and tag0 != 0xFFFF and self.stream[dst_first_obj + 2] == 0x2D:
                bg = anchor.parse_at(self.stream, self.info, dst_first_obj + 2, include_static=True)
                if bg is not None and bg.parsed_fully and bg.end_offset > dst_first_obj + 2:
                    dst_insert_pos = bg.end_offset
        return dst_insert_pos

    def clone_widgets(
        self,
        source_offsets: list[int],
        *,
        target_window: str | None = None,
    ) -> dict[str, Any]:
        """克隆工程中已有控件（如指示灯 0x17、文本框 0x15、数值显示 0x1E 等）并插入目标窗口。

        自动完成：
            1. 精确提取源控件完整字节块（标准化为 CPartObject 0x8001 标签）；
            2. 为新控件自动分配目标窗口内递增的 seq_index；
            3. 目标窗口 obj_count + N；
            4. 同步重定位插入点之后全工程所有受影响的 MFC 类标签（CCharDouble / stABStructInfo /
               CTagObject / CDataLog / CDataFormat / CEventLog 及邮件子对象 / CMacroObject）；
            5. 写入内存流后回读校验每个新控件与 MFC 尾段完整性。
        """
        if not source_offsets:
            raise DocumentError("source_offsets 不能为空")

        # 若此前有变长字段修改尚未刷入流，先按字段位移修正传入的旧偏移，再刷入内存流
        if self.edits:
            raw_patches = self.patches()
            adjusted: list[int] = []
            for o in source_offsets:
                off_i = int(o)
                shift = sum(len(data) - (end - start) for start, end, data in raw_patches if end <= off_i)
                adjusted.append(off_i + shift)
            source_offsets = adjusted
            self.commit_in_memory()

        wins = self.list_windows()
        if not wins:
            raise DocumentError("工程中未找到任何窗口")

        # 解析并校验每个源控件（允许同一源控件在列表中出现多次，实现一键复制多个）
        parsed_sources: list[tuple[int, Widget, bytes]] = []
        for raw_off in source_offsets:
            off = int(raw_off)
            if off < 2 or off >= len(self.stream):
                raise DocumentError(f"源控件偏移越界: 0x{off:X}")
            src_idx = self._window_index_for_offset(wins, off)
            if src_idx < 0:
                raise DocumentError(f"源控件 0x{off:X} 不属于任何窗口")
            w = anchor.parse_at(self.stream, self.info, off, include_static=True)
            if w is None or not w.parsed_fully or w.end_offset <= off:
                raise DocumentError(f"源控件 0x{off:X} 无法完整解析尾部边界，无法克隆")
            if w.part_type not in CLONEABLE_PART_TYPES:
                raise DocumentError(
                    f"源控件 0x{off:X} ({w.type_name}, 0x{w.part_type:02X}) 暂不支持克隆；"
                    f"当前支持指示灯(0x17/0x18)、文本框(0x15)、数值显示/输入(0x1E/0x1D)、开关/按钮(0x19/0x1B/0x21)等常规控件"
                )

            nxt_win_present = (wins[src_idx + 1][0] - 8) if src_idx + 1 < len(wins) else len(self.stream)
            if w.end_offset > nxt_win_present:
                raise DocumentError(f"源控件 0x{off:X} 结束偏移超出窗口范围")
            if w.end_offset < nxt_win_present:
                nxt_tag = struct.unpack_from("<H", self.stream, w.end_offset)[0]
                is_empty_slot = self.stream[w.end_offset : w.end_offset + 4] == b"\x00\x00\x00\x00"
                if nxt_tag != 0xFFFF and not (nxt_tag & 0x8000) and not is_empty_slot:
                    raise DocumentError(
                        f"源控件 0x{off:X} 尾部 0x{w.end_offset:X} 后紧接非对象标签 0x{nxt_tag:04X}，拒绝克隆"
                    )

            # 提取对象体并标准化前置 MFC 标签为 0x8001 (CPartObject)
            tag = struct.unpack_from("<H", self.stream, off - 2)[0]
            if tag == 0x8001:
                raw_blob = self.stream[off - 2 : w.end_offset]
            elif off >= 17 and self.stream[off - 17 : off] == b"\xff\xff\x01\x00\x0b\x00CPartObject":
                raw_blob = struct.pack("<H", 0x8001) + self.stream[off : w.end_offset]
            else:
                raise DocumentError(
                    f"源控件 0x{off:X} 前置 MFC 标签为 0x{tag:04X}（非 CPartObject 0x8001），拒绝克隆"
                )

            # 严禁克隆体内含 0xFFFF 类注册的复合对象
            if mfc_reloc.find_all_class_regs(raw_blob, 2):
                raise DocumentError(f"源控件 0x{off:X} 内部包含 MFC 类注册，拒绝克隆")

            parsed_sources.append((src_idx, w, raw_blob))

        # 确定目标窗口：省略时默认克隆到第一个源控件所在窗口
        if target_window:
            dst_idx, dst_off, dst_title = self._resolve_window(target_window)
        else:
            dst_idx = parsed_sources[0][0]
            dst_off, dst_title = wins[dst_idx]

        dst_lcnt, dst_ocnt_off, dst_ocnt, dst_first_obj = anchor.parse_window_layer0(self.stream, dst_off)
        if dst_lcnt != 1:
            raise DocumentError(f"目标窗口 {dst_title!r} 有 {dst_lcnt} 个图层，当前仅支持单图层窗口")

        dst_insert_pos = self._find_window_insert_pos(wins, dst_idx, dst_ocnt, dst_first_obj)

        # 统计目标窗口内各 part_type 当前最大的 seq_index，给新克隆控件依次分配唯一序号
        dst_end = (wins[dst_idx + 1][0] - 8) if dst_idx + 1 < len(wins) else len(self.stream)
        existing_in_dst = anchor.locate_in_range(self.stream, self.info, dst_off, dst_end, include_static=True)
        max_seq_by_type: dict[int, int] = {}
        for ew in existing_in_dst:
            sf = ew.fields.get("seq_index")
            if sf is not None:
                cur_max = max_seq_by_type.get(ew.part_type, -1)
                if int(sf.value) > cur_max:
                    max_seq_by_type[ew.part_type] = int(sf.value)

        cloned_blobs: list[bytes] = []
        expected_clones: list[tuple[int, int, int, int, Widget]] = []  # (rel_start, blob_len, pt, new_seq, src_w)
        rel_cursor = 0
        for _src_idx, src_w, raw_blob in parsed_sources:
            blob_ba = bytearray(raw_blob)
            new_seq = max_seq_by_type.get(src_w.part_type, -1) + 1
            max_seq_by_type[src_w.part_type] = new_seq
            sf = src_w.fields.get("seq_index")
            if sf is not None:
                # raw_blob[2:] 对应 self.stream[src_w.offset : src_w.end_offset]
                rel_seq = 2 + (sf.start - src_w.offset)
                if 2 <= rel_seq and rel_seq + 4 <= len(blob_ba):
                    struct.pack_into("<I", blob_ba, rel_seq, new_seq)
            blob_bytes = bytes(blob_ba)
            cloned_blobs.append(blob_bytes)
            expected_clones.append((rel_cursor, len(blob_bytes), src_w.part_type, new_seq, src_w))
            rel_cursor += len(blob_bytes)

        delta = len(cloned_blobs)
        # 计算插入点之后全部 MFC 类标签重定位补丁
        try:
            reloc_patches, reloc_counts = mfc_reloc.build_relocation_patches(self.stream, dst_insert_pos, delta)
        except mfc_reloc.MfcRelocationError as exc:
            raise DocumentError(str(exc)) from exc

        patches: list[tuple[int, int, bytes]] = [
            (dst_ocnt_off, dst_ocnt_off + 4, struct.pack("<I", dst_ocnt + delta)),
            (dst_insert_pos, dst_insert_pos, b"".join(cloned_blobs)),
        ]
        patches.extend(reloc_patches)
        new_stream = apply_patches(self.stream, patches)

        # 回读校验 1：窗口总数与目标窗口 obj_count
        new_wins = anchor.find_windows(new_stream)
        if len(new_wins) != len(wins):
            raise DocumentError(f"克隆后窗口数量变化 ({len(wins)} -> {len(new_wins)})，已中止")
        _, _, new_dst_ocnt, _ = anchor.parse_window_layer0(new_stream, new_wins[dst_idx][0])
        if new_dst_ocnt != dst_ocnt + delta:
            raise DocumentError(f"克隆后目标窗口 obj_count 校验失败 ({new_dst_ocnt} != {dst_ocnt + delta})")

        # 回读校验 2：逐个解析新插入的克隆控件
        inserted_details: list[dict[str, Any]] = []
        for rel_start, blob_len, expected_pt, expected_seq, src_w in expected_clones:
            new_type_off = dst_insert_pos + rel_start + 2
            cw = anchor.parse_at(new_stream, self.info, new_type_off, include_static=True)
            if cw is None or not cw.parsed_fully:
                raise DocumentError(f"克隆后无法在新偏移 0x{new_type_off:X} 回读控件")
            if cw.part_type != expected_pt:
                raise DocumentError(f"克隆后控件类型不符: 期望 0x{expected_pt:02X}，实际 0x{cw.part_type:02X}")
            if cw.end_offset != dst_insert_pos + rel_start + blob_len:
                raise DocumentError(
                    f"克隆后控件尾边界不符: 期望 0x{dst_insert_pos + rel_start + blob_len:X}，实际 0x{cw.end_offset:X}"
                )
            inserted_details.append({
                "source_offset": hex(src_w.offset),
                "new_offset": hex(new_type_off),
                "part_type": f"0x{cw.part_type:02X}",
                "type_name": cw.type_name,
                "seq_index": expected_seq,
                "rect": list(cw.rect) if cw.rect is not None else None,
                "labels": [t for t in cw.labels if t and t.strip()],
                "bytes": blob_len,
            })

        # 回读校验 3：确认新流的 MFC 尾段依然可完整解析（证明平移后的类标签无错位）
        new_after_insert = dst_insert_pos + rel_cursor
        try:
            re_relocs = mfc_reloc.collect_mfc_tag_relocations(new_stream, new_after_insert)
        except mfc_reloc.MfcRelocationError as exc:
            raise DocumentError(f"克隆后 MFC 尾段自检失败: {exc}") from exc
        if len(re_relocs) != len(reloc_patches):
            raise DocumentError(
                f"克隆后 MFC 类标签数量变化 ({len(reloc_patches)} -> {len(re_relocs)})，已中止"
            )

        self.stream = new_stream
        self._windows_cache = new_wins
        self._dirty = True
        self._committed_widgets += delta
        return {
            "cloned_count": delta,
            "target_window": dst_title,
            "target_obj_count_before": dst_ocnt,
            "target_obj_count_after": new_dst_ocnt,
            "relocated_mfc_tags": len(reloc_patches),
            "relocated_by_class": reloc_counts,
            "cloned": inserted_details,
        }

    # ---- 保存 ----

    def patches(self) -> list[tuple[int, int, bytes]]:
        out = []
        for edit in self.edits.values():
            for field, value in edit.fields.values():
                out.append((field.start, field.end, field.encode(value)))
        return out

    def build_stream(self) -> bytes:
        if not self.edits:
            return self.stream
        return apply_patches(self.stream, self.patches())

    def save(self, out_path: str) -> dict[str, Any]:
        new_stream = self.build_stream()
        if self.edits:
            self._verify(new_stream)
        elif not self._dirty and container.pack(self.stream, self.info) != self.raw:
            raise DocumentError("未修改但重新打包与原始文件不一致，已中止")

        out = container.pack(new_stream, self.info)
        with open(out_path, "wb") as f:
            f.write(out)
        return {
            "out_path": out_path,
            "bytes": len(out),
            "changed_widgets": self._committed_widgets + len(self.edits),
            "changed_fields": self._committed_fields + sum(len(e.fields) for e in self.edits.values()),
            "stream_delta": len(new_stream) - len(self.stream),
            "sha256": hashlib.sha256(out).hexdigest(),
        }

    def _verify(self, new_stream: bytes) -> None:
        delta = len(new_stream) - len(self.stream)
        cum = 0  # 前面控件因字段变长/变短造成的累计位移
        for offset, edit in sorted(self.edits.items()):
            new_desc = edit.fields.get("description", (None, edit.description))[1]
            if new_desc:
                hits = anchor.locate_by_text(new_stream, self.info, new_desc, limit=50)
                if not hits:
                    raise DocumentError(f"改写后找不到控件（描述={new_desc!r}）")
                target = min(hits, key=lambda w: abs(w.offset - offset))
            else:
                # 控件没有描述：按"原偏移 + 累计位移"重新解析
                target = None
                for shift in (0, -2, 2, -4, 4, -8, 8, -16, 16):
                    candidate = anchor.parse_at(new_stream, self.info, offset + cum + shift, include_static=True)
                    if candidate is not None:
                        target = candidate
                        break
                if target is None:
                    raise DocumentError(
                        f"改写后无法定位控件（偏移 0x{offset:X} 累计位移 {cum} 地址={edit.address!r}）"
                    )
            for name, (_field, value) in edit.fields.items():
                actual = target.fields[name].value if name in target.fields else None
                expected = tuple(value) if isinstance(value, tuple) else value
                if actual != expected:
                    raise DocumentError(
                        f"改写后字段不一致: 描述={new_desc!r} 字段={name} 期望={value!r} 实际={actual!r}"
                    )
            cum += sum(len(f.encode(v)) - (f.end - f.start) for f, v in edit.fields.values())

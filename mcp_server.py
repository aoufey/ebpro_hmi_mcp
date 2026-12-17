"""威纶通 EasyBuilder Pro 工程 (.emtp/.cmtp) 编辑 MCP —— stdio JSON-RPC，零第三方依赖。

基于 langsisi/ebpro_hmi_mcp 扩展，新增：
    hmi_list_windows        列出工程所有窗口页面
    hmi_inspect_window      提取窗口完整空间布局（文字、指示灯颜色、按钮、邻近说明文字、当前绑定）
    hmi_list_embedded_tags  直接读取 CMTP 内嵌的 TIA UDT / DB 标签库
    hmi_lookup_io           检索外部 Excel (.xlsx) / CSV / JSON IO 表与变量表，自动转换西门子地址
    hmi_set_widgets         支持按 offset 或 description 批量修改绝对地址（含 siemens_address 自动换算）/符号标签/设备名/文字/上下限
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ebpro_hmi import container  # noqa: E402
from ebpro_hmi.anchor import Widget  # noqa: E402
from ebpro_hmi.assets import PictureColorResolver, extract_embedded_tia_tags  # noqa: E402
from ebpro_hmi.document import Document, DocumentError  # noqa: E402
from ebpro_hmi.io_table import (  # noqa: E402
    REG_TO_SIEMENS_AREA,
    SIEMENS_AREA_TO_REG,
    eb_to_siemens,
    load_io_table,
    search_io_entries,
    siemens_to_eb,
)
from ebpro_hmi.spatial import build_window_layout  # noqa: E402

SERVER_INFO = {"name": "ebpro-hmi", "version": "0.5.0"}
PROTOCOL_VERSION = "2024-11-05"

_SESSIONS: dict[str, Document] = {}
_RESOLVERS: dict[str, PictureColorResolver] = {}
_IO_CACHE: dict[str, dict[str, Any]] = {}
_CURRENT: str | None = None
_USE_CONTENT_LENGTH: bool = False


# --------------------------------------------------------------------------
# 会话与辅助函数
# --------------------------------------------------------------------------


def _doc(file: str | None) -> Document:
    global _CURRENT
    if file:
        if file not in _SESSIONS:
            _SESSIONS[file] = Document.load(file)
        _CURRENT = file
        return _SESSIONS[file]
    if _CURRENT is None:
        raise DocumentError("还没有打开工程，请先调用 hmi_open")
    return _SESSIONS[_CURRENT]


def _resolver(file: str | None) -> PictureColorResolver:
    doc = _doc(file)
    key = file or _CURRENT or ""
    if key not in _RESOLVERS:
        wins = doc.list_windows()
        first_win = wins[0][0] if wins else len(doc.stream)
        _RESOLVERS[key] = PictureColorResolver(doc.stream, first_window_offset=first_win)
    return _RESOLVERS[key]


def _io_table(path: str) -> dict[str, Any]:
    if path not in _IO_CACHE:
        _IO_CACHE[path] = load_io_table(path)
    return _IO_CACHE[path]


def _widget_brief(w: Widget) -> dict[str, Any]:
    slots = []
    for i, s in enumerate(w.slots):
        if s.device_name or s.address_str or s.tag_name:
            entry: dict[str, Any] = {
                "index": i,
                "device": s.device_name,
                "reg_type": s.reg_type,
                "area": REG_TO_SIEMENS_AREA.get(s.reg_type, ""),
                "address": s.address_str,
                "tag": s.tag_name,
                "tag_type": s.tag_type,
                "data_width": s.data_width,
            }
            siem = eb_to_siemens(s.reg_type, s.address_str)
            if siem:
                entry["siemens"] = siem
            slots.append(entry)
    return {
        "offset": hex(w.offset),
        "part_type": f"0x{w.part_type:02X}",
        "type_name": w.type_name,
        "description": w.description,
        "labels": list(dict.fromkeys(t.strip() for t in w.labels if t and t.strip())),
        "rect": list(w.rect) if w.rect is not None else None,
        "slots": slots,
        "limits": list(w.limits) if w.limits is not None else None,
        "editable_fields": sorted(w.fields),
    }


def _pick_default_slot(widget: Widget) -> int:
    """选择默认修改的地址槽：数值/字设类优先 slot3..5，位灯/位开关类优先 slot0。"""
    if widget.part_type in (0x1D, 0x1E, 0x1A, 0x1C):
        for slot in (3, 4, 5):
            if widget.slots[slot].tag_name or widget.slots[slot].address_str not in ("", "0"):
                return slot
        return 3
    for slot in (0, 1, 3, 4, 5):
        if widget.slots[slot].tag_name or widget.slots[slot].address_str not in ("", "0"):
            return slot
    return 0


def _apply_slot_update(doc: Document, widget: Widget, spec: dict[str, Any], changed: list[str]) -> None:
    slot = int(spec["slot"]) if spec.get("slot") is not None else _pick_default_slot(widget)
    prefix = f"slot{slot}"

    # 1. 支持直接传西门子地址，如 "Q50.2" / "I50.6" / "M12.3" / "DB200.DBX102.3"
    siemens_addr = spec.get("siemens_address")
    if siemens_addr:
        conv = siemens_to_eb(str(siemens_addr))
        if conv is None:
            raise DocumentError(f"无法解析西门子地址: {siemens_addr!r}（示例: I50.6, Q24.2, M12.3, DB200.DBX102.3）")
        doc.set(widget, f"{prefix}.reg_type", conv["reg_type"])
        doc.set(widget, f"{prefix}.address", conv["address"])
        changed.append(f"{prefix}.reg_type={conv['reg_type']}({conv['area']})")
        changed.append(f"{prefix}.address={conv['address']}({conv['siemens']})")
        # 若从符号标签切回绝对地址，且未显式指定 tag，则清空 tag 避免冲突
        if "tag" not in spec and f"{prefix}.tag" in widget.fields and widget.slots[slot].tag_name:
            doc.set(widget, f"{prefix}.tag", "")
            changed.append(f"{prefix}.tag=''")

    # 2. 显式指定 area / reg_type / address
    if spec.get("area") is not None:
        area = str(spec["area"])
        if area not in SIEMENS_AREA_TO_REG:
            raise DocumentError(f"未知区域 {area!r}，支持: {sorted(SIEMENS_AREA_TO_REG)}")
        reg_type = SIEMENS_AREA_TO_REG[area]
        doc.set(widget, f"{prefix}.reg_type", reg_type)
        changed.append(f"{prefix}.reg_type={reg_type}({area})")
    elif spec.get("reg_type") is not None:
        reg_type = int(spec["reg_type"])
        doc.set(widget, f"{prefix}.reg_type", reg_type)
        changed.append(f"{prefix}.reg_type={reg_type}")

    if spec.get("address") is not None:
        addr = str(spec["address"])
        doc.set(widget, f"{prefix}.address", addr)
        changed.append(f"{prefix}.address={addr}")

    # 3. 符号标签
    if "tag" in spec and spec["tag"] is not None:
        tag = str(spec["tag"])
        doc.set(widget, f"{prefix}.tag", tag)
        changed.append(f"{prefix}.tag={tag}")

    # 4. 设备名
    if spec.get("device") is not None:
        dev = str(spec["device"])
        dev_slot = int(spec.get("device_slot", slot))
        doc.set(widget, f"slot{dev_slot}.device_name", dev)
        changed.append(f"slot{dev_slot}.device_name={dev}")


def _apply_item(doc: Document, item: dict[str, Any]) -> dict[str, Any]:
    if item.get("offset") is not None:
        off_raw = item["offset"]
        offset = int(str(off_raw), 0)
        widget = doc.locate_offset(offset, include_static=True)
    else:
        desc = item.get("description")
        if not desc:
            raise DocumentError("每一项都需要 offset（推荐）或 description")
        hits = doc.locate(description=desc)
        if not hits:
            raise DocumentError(f"找不到描述为 {desc!r} 的控件")
        if len(hits) > 1 and item.get("index") is None:
            raise DocumentError(f"描述 {desc!r} 命中 {len(hits)} 个控件，请改用 offset 或加 index")
        widget = hits[int(item.get("index", 0)) if len(hits) > 1 else 0]

    changed: list[str] = []

    # 支持一次改多个槽位（例如交替开关 TS 同时改读槽 slot0 和写槽 slot1）
    if isinstance(item.get("slots"), list):
        for slot_spec in item["slots"]:
            _apply_slot_update(doc, widget, slot_spec, changed)
    elif any(item.get(k) is not None for k in ("siemens_address", "area", "reg_type", "address", "tag", "device")):
        _apply_slot_update(doc, widget, item, changed)

    if item.get("limits") is not None:
        doc.set_limits(widget, item["limits"])
        changed.append(f"limits={list(item['limits'])}")

    if item.get("text") is not None or item.get("labels") is not None:
        changed.extend(doc.set_text(widget, text=item.get("text"), labels=item.get("labels")))

    if item.get("new_description") is not None:
        doc.set_description(widget, str(item["new_description"]))
        changed.append(f"description={item['new_description']}")

    if any(item.get(k) is not None for k in ("left", "top", "width", "height")):
        changed.extend(
            doc.set_widget_rect(
                widget,
                left=item.get("left"),
                top=item.get("top"),
                width=item.get("width"),
                height=item.get("height"),
            )
        )
    if item.get("dx") is not None or item.get("dy") is not None:
        changed.extend(doc.move_widget(widget, int(item.get("dx", 0)), int(item.get("dy", 0))))

    for key, value in (item.get("fields") or {}).items():
        doc.set(widget, key, value)
        changed.append(f"{key}={value}")

    if not changed:
        raise DocumentError(f"控件 0x{widget.offset:X} 未指定任何修改字段")

    return {
        "offset": hex(widget.offset),
        "part_type": f"0x{widget.part_type:02X}",
        "type_name": widget.type_name,
        "description": widget.description,
        "changed": changed,
    }


# --------------------------------------------------------------------------
# MCP 工具实现
# --------------------------------------------------------------------------


def tool_open(args: dict[str, Any]) -> dict[str, Any]:
    path = args["file"]
    doc = Document.load(path)
    _SESSIONS[path] = doc
    _RESOLVERS.pop(path, None)
    global _CURRENT
    _CURRENT = path
    wins = doc.list_windows()
    return {
        "file": path,
        "format": f"0x{doc.info.format:X}",
        "format2": f"0x{doc.info.format2:X}",
        "ebpro_version": doc.info.version,
        "archive_version": f"0x{doc.info.archive_version:X}",
        "bytes": len(doc.raw),
        "encrypted": doc.info.encrypted,
        "window_count": len(wins),
    }


def tool_list_windows(args: dict[str, Any]) -> dict[str, Any]:
    doc = _doc(args.get("file"))
    kw = (args.get("keyword") or "").strip()
    wins = doc.list_windows()
    out = [
        {"index": i, "offset": hex(off), "title": title}
        for i, (off, title) in enumerate(wins)
        if not kw or kw in title
    ]
    return {"count": len(out), "windows": out}


def tool_inspect_window(args: dict[str, Any]) -> dict[str, Any]:
    doc = _doc(args.get("file"))
    title = args["window"]
    include_colors = args.get("include_colors", True)
    include_texts = args.get("include_texts", True)
    raw_types = args.get("part_types")
    part_types = {int(str(x), 0) for x in raw_types} if raw_types else None

    widgets = doc.locate_window(title, include_static=True)
    resolver = _resolver(args.get("file")) if include_colors else None
    return build_window_layout(
        title,
        widgets,
        resolver,
        include_texts=include_texts,
        part_types=part_types,
    )


def tool_list_embedded_tags(args: dict[str, Any]) -> dict[str, Any]:
    doc = _doc(args.get("file"))
    wins = doc.list_windows()
    last_win_off = wins[-1][0] if wins else 0
    data = extract_embedded_tia_tags(doc.stream, last_window_offset=last_win_off)

    kw = (args.get("keyword") or "").strip().lower()
    if kw:
        data["udts"] = {
            k: [m for m in v if kw in k.lower() or kw in m["name"].lower() or kw in m.get("comment", "").lower()]
            for k, v in data["udts"].items()
        }
        data["udts"] = {k: v for k, v in data["udts"].items() if v}
        data["blocks"] = {
            k: [m for m in v if kw in k.lower() or kw in m["name"].lower() or kw in m.get("comment", "").lower()]
            for k, v in data["blocks"].items()
        }
        data["blocks"] = {k: v for k, v in data["blocks"].items() if v}
        data["udt_count"] = len(data["udts"])
        data["block_count"] = len(data["blocks"])
        data["total_members"] = sum(len(v) for v in data["udts"].values()) + sum(len(v) for v in data["blocks"].values())
    return data


def tool_lookup_io(args: dict[str, Any]) -> dict[str, Any]:
    path = args["io_file"]
    table = _io_table(path)
    query = (args.get("query") or "").strip()
    if not query and not args.get("sheet") and not args.get("area"):
        return {
            "file": table["file"],
            "total": table["total"],
            "sheets": table["sheets"],
            "equipment_count": table["equipment_count"],
            "sample_entries": table["entries"][:15],
        }
    hits = search_io_entries(
        table,
        query,
        sheet=args.get("sheet"),
        area=args.get("area"),
        limit=int(args.get("limit", 40)),
    )
    return {
        "file": table["file"],
        "query": query,
        "count": len(hits),
        "matches": hits,
    }


def tool_find(args: dict[str, Any]) -> dict[str, Any]:
    doc = _doc(args.get("file"))
    hits = doc.locate(
        description=args.get("description"),
        tag=args.get("tag"),
        limit=int(args.get("limit", 100)),
    )
    if args.get("part_type") is not None:
        wanted = int(str(args["part_type"]), 0)
        hits = [w for w in hits if w.part_type == wanted]
    return {"count": len(hits), "widgets": [_widget_brief(w) for w in hits]}


def tool_set(args: dict[str, Any]) -> dict[str, Any]:
    doc = _doc(args.get("file"))
    items = args.get("items") or []
    if not items:
        raise DocumentError("items 不能为空")
    results = [_apply_item(doc, item) for item in items]
    total = sum(len(r["changed"]) for r in results)
    return {"updated_widgets": len(results), "updated_fields": total, "details": results}


def tool_apply_csv(args: dict[str, Any]) -> dict[str, Any]:
    doc = _doc(args.get("file"))
    path = args["csv_path"]
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    items = []
    for row in rows:
        item: dict[str, Any] = {}
        off = (row.get("offset") or row.get("偏移") or "").strip()
        desc = (row.get("描述") or row.get("description") or "").strip()
        if off:
            item["offset"] = off
        elif desc:
            item["description"] = desc
        else:
            continue
        if row.get("西门子地址") or row.get("siemens_address"):
            item["siemens_address"] = (row.get("西门子地址") or row.get("siemens_address") or "").strip()
        tag = (row.get("标签") or row.get("新标签") or row.get("tag") or "").strip()
        if tag:
            item["tag"] = tag
        if row.get("设备") or row.get("device"):
            item["device"] = (row.get("设备") or row.get("device") or "").strip()
        limits = [(row.get(k) or "").strip() for k in ("设备下限", "设备上限", "输入下限", "输入上限")]
        if all(limits):
            item["limits"] = [float(x) for x in limits]
        new_desc = (row.get("新描述") or "").strip()
        if new_desc:
            item["new_description"] = new_desc
        new_text = (row.get("文本") or row.get("新文本") or row.get("text") or "").strip()
        if new_text:
            item["text"] = new_text
        items.append(item)
    if not items:
        raise DocumentError("CSV 里没有有效行")
    return tool_set({"file": args.get("file"), "items": items})


def _widget_bbox(doc: Document, widget: Widget) -> tuple[int, int, int, int]:
    return (
        int(doc._current_val(widget, "rect.left")),
        int(doc._current_val(widget, "rect.top")),
        int(doc._current_val(widget, "rect.right")),
        int(doc._current_val(widget, "rect.bottom")),
    )


def _group_bbox(doc: Document, group: list[Widget]) -> tuple[int, int, int, int]:
    boxes = [_widget_bbox(doc, w) for w in group]
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def tool_arrange(args: dict[str, Any]) -> dict[str, Any]:
    """对齐、等距分布、按顺序网格重排控件或控件组（文字坐标自动跟随平移）。"""
    doc = _doc(args.get("file"))
    mode = (args.get("mode") or "align").strip().lower()

    raw_groups = args.get("groups")
    raw_offsets = args.get("offsets")
    if raw_groups:
        groups = [
            [doc.locate_offset(int(str(o), 0), include_static=True) for o in g]
            for g in raw_groups
            if g
        ]
    elif raw_offsets:
        groups = [[doc.locate_offset(int(str(o), 0), include_static=True)] for o in raw_offsets]
    else:
        raise DocumentError("需要提供 offsets 或 groups")

    if not groups:
        raise DocumentError("没有可排版的控件")

    bboxes = [_group_bbox(doc, g) for g in groups]
    moves: list[tuple[int, int]] = [(0, 0)] * len(groups)

    if mode == "align":
        align = (args.get("align") or "left").strip().lower()
        target = args.get("target")
        if align == "left":
            ref = int(target) if target is not None else min(b[0] for b in bboxes)
            moves = [(ref - b[0], 0) for b in bboxes]
        elif align == "right":
            ref = int(target) if target is not None else max(b[2] for b in bboxes)
            moves = [(ref - b[2], 0) for b in bboxes]
        elif align == "top":
            ref = int(target) if target is not None else min(b[1] for b in bboxes)
            moves = [(0, ref - b[1]) for b in bboxes]
        elif align == "bottom":
            ref = int(target) if target is not None else max(b[3] for b in bboxes)
            moves = [(0, ref - b[3]) for b in bboxes]
        elif align == "center_x":
            ref = int(target) if target is not None else (bboxes[0][0] + bboxes[0][2]) // 2
            moves = [(ref - (b[0] + b[2]) // 2, 0) for b in bboxes]
        elif align == "center_y":
            ref = int(target) if target is not None else (bboxes[0][1] + bboxes[0][3]) // 2
            moves = [(0, ref - (b[1] + b[3]) // 2) for b in bboxes]
        else:
            raise DocumentError(f"未知 align 模式: {align!r}（支持 left/right/top/bottom/center_x/center_y）")

    elif mode == "distribute":
        axis = (args.get("axis") or "vertical").strip().lower()
        gap = args.get("gap")
        step = args.get("step")
        if axis == "vertical":
            cur_y = int(args["start_y"]) if args.get("start_y") is not None else bboxes[0][1]
            if step is not None:
                s = int(step)
                moves = [(0, (cur_y + i * s) - b[1]) for i, b in enumerate(bboxes)]
            elif gap is not None:
                g = int(gap)
                y = cur_y
                moves = []
                for b in bboxes:
                    moves.append((0, y - b[1]))
                    y += (b[3] - b[1]) + g
            elif len(bboxes) >= 2:
                total_h = sum(b[3] - b[1] for b in bboxes)
                span = bboxes[-1][3] - bboxes[0][1]
                auto_gap = (span - total_h) / (len(bboxes) - 1)
                y = float(bboxes[0][1])
                moves = []
                for b in bboxes:
                    moves.append((0, round(y) - b[1]))
                    y += (b[3] - b[1]) + auto_gap
        elif axis == "horizontal":
            cur_x = int(args["start_x"]) if args.get("start_x") is not None else bboxes[0][0]
            if step is not None:
                s = int(step)
                moves = [((cur_x + i * s) - b[0], 0) for i, b in enumerate(bboxes)]
            elif gap is not None:
                g = int(gap)
                x = cur_x
                moves = []
                for b in bboxes:
                    moves.append((x - b[0], 0))
                    x += (b[2] - b[0]) + g
            elif len(bboxes) >= 2:
                total_w = sum(b[2] - b[0] for b in bboxes)
                span = bboxes[-1][2] - bboxes[0][0]
                auto_gap = (span - total_w) / (len(bboxes) - 1)
                x = float(bboxes[0][0])
                moves = []
                for b in bboxes:
                    moves.append((round(x) - b[0], 0))
                    x += (b[2] - b[0]) + auto_gap
        else:
            raise DocumentError(f"未知 axis: {axis!r}（支持 vertical/horizontal）")

    elif mode == "grid":
        cols = max(1, int(args.get("columns", 1)))
        start_x = int(args["start_x"]) if args.get("start_x") is not None else min(b[0] for b in bboxes)
        start_y = int(args["start_y"]) if args.get("start_y") is not None else min(b[1] for b in bboxes)
        max_w = max(b[2] - b[0] for b in bboxes)
        max_h = max(b[3] - b[1] for b in bboxes)
        col_step = int(args["col_step"]) if args.get("col_step") is not None else max_w + int(args.get("col_gap", 16))
        row_step = int(args["row_step"]) if args.get("row_step") is not None else max_h + int(args.get("row_gap", 12))
        fill_order = (args.get("fill_order") or "row").strip().lower()
        rows_per_col = max(1, (len(bboxes) + cols - 1) // cols)

        moves = []
        for idx, b in enumerate(bboxes):
            if fill_order == "col":
                c = idx // rows_per_col
                r = idx % rows_per_col
            else:
                r = idx // cols
                c = idx % cols
            tx = start_x + c * col_step
            ty = start_y + r * row_step
            moves.append((tx - b[0], ty - b[1]))
    else:
        raise DocumentError(f"未知 mode: {mode!r}（支持 align/distribute/grid）")

    details = []
    moved_widgets = 0
    for grp_idx, (grp, (dx, dy)) in enumerate(zip(groups, moves)):
        if dx == 0 and dy == 0:
            continue
        for w in grp:
            doc.move_widget(w, dx, dy)
            moved_widgets += 1
        nb = _group_bbox(doc, grp)
        details.append({
            "group_index": grp_idx,
            "offsets": [hex(w.offset) for w in grp],
            "dx": dx,
            "dy": dy,
            "new_bbox": list(nb),
        })

    return {
        "mode": mode,
        "group_count": len(groups),
        "moved_widgets": moved_widgets,
        "details": details,
    }


def tool_move_to_window(args: dict[str, Any]) -> dict[str, Any]:
    doc = _doc(args.get("file"))
    raw_offsets = args.get("offsets") or []
    offsets = [int(str(o), 0) for o in raw_offsets]
    target_window = args["target_window"]
    return doc.move_widgets_to_window(offsets, target_window)


_CLONE_OVERRIDE_KEYS = frozenset({
    "text", "labels", "slot", "siemens_address", "area", "reg_type", "address",
    "tag", "device", "device_slot", "slots", "dx", "dy", "left", "top",
    "width", "height", "limits", "new_description", "fields",
})


def tool_clone_widgets(args: dict[str, Any]) -> dict[str, Any]:
    """克隆工程中已有控件（指示灯/文本框/数值显示等）并可选同步修改坐标、文字、地址或标签。"""
    doc = _doc(args.get("file"))
    items = args.get("items") or []
    if not items:
        raise DocumentError("items 不能为空")
    target_window = args.get("target_window")

    expanded_offsets: list[int] = []
    expanded_specs: list[dict[str, Any]] = []
    for item in items:
        raw_src = item.get("source_offset") or item.get("offset")
        if raw_src is None:
            raise DocumentError("每一项都需要 source_offset（被复制模板控件的 offset）")
        src_off = int(str(raw_src), 0)
        count = int(item.get("count", 1))
        if count < 1 or count > 200:
            raise DocumentError(f"count 必须在 1..200 之间，收到 {count}")
        for _ in range(count):
            expanded_offsets.append(src_off)
            expanded_specs.append(item)

    res = doc.clone_widgets(expanded_offsets, target_window=target_window)

    # 若调用方同时指定了坐标/文字/地址/标签等覆盖字段，立即应用到对应的新控件并提交
    cloned_details = res["cloned"]
    has_overrides = False
    for detail, spec in zip(cloned_details, expanded_specs):
        override = {k: v for k, v in spec.items() if k in _CLONE_OVERRIDE_KEYS and v is not None}
        if override:
            override["offset"] = detail["new_offset"]
            edit_res = _apply_item(doc, override)
            detail["changed"] = edit_res["changed"]
            has_overrides = True

    if has_overrides and doc.edits:
        raw_patches = doc.patches()
        for detail in cloned_details:
            orig_off = int(detail["new_offset"], 0)
            shift = sum(len(data) - (end - start) for start, end, data in raw_patches if end <= orig_off)
            detail["new_offset"] = hex(orig_off + shift)
        doc.commit_in_memory()
        # 刷新每个克隆控件的最新 rect 与 labels 以便调用方直接查看
        for detail in cloned_details:
            cw = doc.locate_offset(int(detail["new_offset"], 0), include_static=True)
            detail["rect"] = list(cw.rect) if cw.rect is not None else None
            detail["labels"] = [t for t in cw.labels if t and t.strip()]

    res["note"] = (
        "克隆完成且已自动平移全工程受影响的 MFC 类标签；后续偏移已变化，"
        "继续编辑原有控件请重新调用 hmi_inspect_window 获取最新 offset。"
    )
    return res


def tool_save(args: dict[str, Any]) -> dict[str, Any]:
    doc = _doc(args.get("file"))
    out_path = args.get("out_path")
    if not out_path:
        raise DocumentError("需要 out_path（建议另存为新文件名，不要覆盖原工程）")
    if Path(out_path).resolve() == Path(args.get("file") or _CURRENT or "").resolve():
        raise DocumentError("拒绝覆盖原文件，请另存为新文件名")
    return doc.save(out_path)


def tool_verify(args: dict[str, Any]) -> dict[str, Any]:
    path = args["file"]
    with open(path, "rb") as f:
        raw = f.read()
    stream, info = container.unpack(raw)
    rebuilt = container.pack(stream, info)
    return {
        "file": path,
        "bytes": len(raw),
        "repack_identical": rebuilt == raw,
        "format": f"0x{info.format:X}",
        "archive_version": f"0x{info.archive_version:X}",
    }


TOOLS: dict[str, dict[str, Any]] = {
    "hmi_open": {
        "fn": tool_open,
        "description": "打开威纶通 EasyBuilder Pro 工程（.cmtp/.emtp），返回容器信息与窗口数量。",
        "schema": {
            "type": "object",
            "properties": {"file": {"type": "string", "description": "工程文件绝对路径"}},
            "required": ["file"],
        },
    },
    "hmi_list_windows": {
        "fn": tool_list_windows,
        "description": "列出工程中所有窗口页面的标题与偏移，可按 keyword 过滤。",
        "schema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "工程路径，省略则用已打开的工程"},
                "keyword": {"type": "string", "description": "窗口标题关键字过滤"},
            },
        },
    },
    "hmi_inspect_window": {
        "fn": tool_inspect_window,
        "description": "提取指定窗口的完整空间语义地图：所有文字说明、指示灯/按钮/数值元件坐标、自身文字、各状态颜色（如黄=故障/绿红=运行）、当前绑定地址（含西门子格式）以及上下左右最近的邻近文字。",
        "schema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "工程路径，省略则用已打开的工程"},
                "window": {"type": "string", "description": "窗口标题（支持精确或唯一子串）"},
                "part_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选，只返回指定类型码，如 ['0x17', '0x19', '0x1B']",
                },
                "include_colors": {"type": "boolean", "description": "是否解析图片库提取各状态颜色，默认 true"},
                "include_texts": {"type": "boolean", "description": "是否在顶层一并返回全部文字元件，默认 true"},
            },
            "required": ["window"],
        },
    },
    "hmi_list_embedded_tags": {
        "fn": tool_list_embedded_tags,
        "description": "直接从 CMTP 工程文件内嵌数据中读取已导入的 TIA UDT 与 DB 标签结构。",
        "schema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "工程路径，省略则用已打开的工程"},
                "keyword": {"type": "string", "description": "可选关键字，按 UDT/DB 名、成员名或注释过滤"},
            },
        },
    },
    "hmi_lookup_io": {
        "fn": tool_lookup_io,
        "description": "读取并检索外部 IO 表或变量表（支持 .xlsx / .csv / .json），自动将西门子地址转换为威纶通 reg_type + address。",
        "schema": {
            "type": "object",
            "properties": {
                "io_file": {"type": "string", "description": "IO 表或变量表绝对路径（.xlsx / .csv / .json）"},
                "query": {"type": "string", "description": "空格分隔的检索关键词（AND 匹配），留空则返回表摘要"},
                "sheet": {"type": "string", "description": "可选，仅搜索指定工作表名"},
                "area": {"type": "string", "description": "可选，按地址区过滤（I / Q / M / DBnBit / DBn）"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 40"},
            },
            "required": ["io_file"],
        },
    },
    "hmi_find_widgets": {
        "fn": tool_find,
        "description": "按控件描述（支持部分文字）或标签/地址查找控件，返回偏移、类型、坐标、标签文字、各地址槽与可改字段。",
        "schema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "工程路径，省略则用已打开的工程"},
                "description": {"type": "string", "description": "控件描述（可只给一部分）"},
                "tag": {"type": "string", "description": "按标签/地址反查"},
                "part_type": {"type": "string", "description": "控件类型码，如 0x17(位指示灯) 0x19(位开关) 0x1B(交替开关) 0x1D(数值输入)"},
                "limit": {"type": "integer", "description": "最多返回数量，默认 100"},
            },
        },
    },
    "hmi_set_widgets": {
        "fn": tool_set,
        "description": "批量修改控件字段：支持按 offset（推荐，来自 hmi_inspect_window）或 description 定位；可直接修改 text/labels（文本框与按钮/指示灯文字）、siemens_address（如 Q50.2 / I50.6 / DB200.DBX102.3）、tag（符号标签）、device、slots（多槽同时改）、dx/dy/left/top/width/height（位置与尺寸，文字坐标自动联动）、limits、new_description 或任意 fields。",
        "schema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "工程路径，省略则用已打开工程"},
                "items": {
                    "type": "array",
                    "description": "修改项列表",
                    "items": {
                        "type": "object",
                        "properties": {
                            "offset": {"type": "string", "description": "控件偏移（如 '0xA30D2D'），优先于 description"},
                            "description": {"type": "string", "description": "控件描述（无 offset 时使用）"},
                            "index": {"type": "integer", "description": "同描述命中多个时指定第几个"},
                            "text": {"type": "string", "description": "修改显示文字（文本框 0x15 改 label0；多状态按钮/指示灯自动同步所有非空状态标签）"},
                            "labels": {"type": "array", "items": {"type": "string"}, "description": "按状态分别设置 label0, label1, ..."},
                            "slot": {"type": "integer", "description": "改哪个地址槽（0-5），默认自动选择"},
                            "siemens_address": {"type": "string", "description": "西门子绝对地址（如 I50.6 / Q24.2 / M12.3 / DB200.DBX102.3），自动转 reg_type+address"},
                            "area": {"type": "string", "description": "威纶通地址区名（I / Q / M / DBnBit / DBn 等）"},
                            "reg_type": {"type": "integer", "description": "原始 reg_type 字节值"},
                            "address": {"type": "string", "description": "威纶通原始地址串"},
                            "tag": {"type": "string", "description": "西门子/PLC 符号标签名"},
                            "device": {"type": "string", "description": "PLC 设备名"},
                            "device_slot": {"type": "integer", "description": "设备名槽位（默认同 slot）"},
                            "slots": {
                                "type": "array",
                                "description": "同时修改多个槽位（例如交替开关 TS 同时改读槽 0 和写槽 1）",
                                "items": {"type": "object"},
                            },
                            "dx": {"type": "integer", "description": "相对水平平移像素（自动联动文字坐标）"},
                            "dy": {"type": "integer", "description": "相对垂直平移像素（自动联动文字坐标）"},
                            "left": {"type": "integer", "description": "绝对左边界坐标（自动联动文字坐标）"},
                            "top": {"type": "integer", "description": "绝对上边界坐标（自动联动文字坐标）"},
                            "width": {"type": "integer", "description": "新宽度（像素）"},
                            "height": {"type": "integer", "description": "新高度（像素）"},
                            "limits": {"type": "array", "items": {"type": "number"}},
                            "new_description": {"type": "string"},
                            "fields": {"type": "object", "description": "任意字段名 -> 值（如 label0, label1, rect.left 等）"},
                        },
                    },
                },
            },
            "required": ["items"],
        },
    },
    "hmi_arrange_widgets": {
        "fn": tool_arrange,
        "description": "对控件或控件组（如每组=[文本框, 指示灯, 按钮]）执行对齐（align）、等距分布（distribute）或按给定顺序网格重排（grid），自动联动平移所有文字坐标。",
        "schema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "工程路径，省略则用已打开工程"},
                "mode": {"type": "string", "enum": ["align", "distribute", "grid"], "description": "排版模式：align(对齐) / distribute(等距分布) / grid(按顺序网格重排)"},
                "offsets": {"type": "array", "items": {"type": "string"}, "description": "单个控件 offset 列表（按目标顺序排列）"},
                "groups": {
                    "type": "array",
                    "description": "控件组列表，每组为一组关联控件的 offset（如 [文本框, 灯, 按钮]），组内相对位置保持不变，按给定顺序排版",
                    "items": {"type": "array", "items": {"type": "string"}},
                },
                "align": {"type": "string", "enum": ["left", "right", "top", "bottom", "center_x", "center_y"], "description": "mode=align 时的对齐方式"},
                "target": {"type": "integer", "description": "mode=align 时的目标基准坐标（省略则自动取首项或极值）"},
                "axis": {"type": "string", "enum": ["vertical", "horizontal"], "description": "mode=distribute 时的分布方向"},
                "gap": {"type": "integer", "description": "mode=distribute 时的净间距（像素）"},
                "step": {"type": "integer", "description": "mode=distribute 时的固定步距（像素）"},
                "columns": {"type": "integer", "description": "mode=grid 时的列数（默认 1，即单列纵向排列）"},
                "start_x": {"type": "integer", "description": "起始 X 坐标（省略则沿用当前最左坐标）"},
                "start_y": {"type": "integer", "description": "起始 Y 坐标（省略则沿用当前最上坐标）"},
                "col_step": {"type": "integer", "description": "mode=grid 时的列步距（像素）"},
                "row_step": {"type": "integer", "description": "mode=grid 时的行步距（像素）"},
                "col_gap": {"type": "integer", "description": "mode=grid 时未指定 col_step 时的列间距（默认 16）"},
                "row_gap": {"type": "integer", "description": "mode=grid 时未指定 row_step 时的行间距（默认 12）"},
                "fill_order": {"type": "string", "enum": ["row", "col"], "description": "mode=grid 时的填充顺序：row(先行后列，默认) / col(先列后行)"},
            },
            "required": ["mode"],
        },
    },
    "hmi_move_widgets_to_window": {
        "fn": tool_move_to_window,
        "description": "将多余/暂不使用的控件从当前窗口无损迁移到指定的预留空窗口/回收窗口（保持全工程 MFC 对象总数不变，方便后续在 EBPro 中打开该预留窗口一键删除）。",
        "schema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "工程路径，省略则用已打开工程"},
                "offsets": {"type": "array", "items": {"type": "string"}, "description": "要迁移的控件 offset 列表"},
                "target_window": {"type": "string", "description": "目标预留窗口的标题（精确或唯一子串）"},
            },
            "required": ["offsets", "target_window"],
        },
    },
    "hmi_clone_widgets": {
        "fn": tool_clone_widgets,
        "description": "复制工程中已有的控件（如指示灯 0x17/0x18、文本框 0x15、数值显示/输入 0x1E/0x1D、开关/按钮 0x19/0x1B/0x21）新增到当前窗口或指定目标窗口，自动分配 seq_index 并同步重定位全工程后续 MFC 类标签；支持在同一次调用中直接修改新控件的坐标、文字、西门子地址、符号标签与上下限。",
        "schema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description": "工程路径，省略则用已打开工程"},
                "target_window": {"type": "string", "description": "可选，目标窗口标题（精确或唯一子串）；省略则复制到首个源控件所在窗口"},
                "items": {
                    "type": "array",
                    "description": "要克隆的控件列表（支持跨窗口复用已有模板控件）",
                    "items": {
                        "type": "object",
                        "properties": {
                            "source_offset": {"type": "string", "description": "源模板控件的 offset（来自 hmi_inspect_window）"},
                            "count": {"type": "integer", "description": "复制份数（默认 1，最多 200）"},
                            "text": {"type": "string", "description": "可选，直接设置新控件文字"},
                            "labels": {"type": "array", "items": {"type": "string"}, "description": "可选，按状态设置新控件各状态文字"},
                            "slot": {"type": "integer", "description": "可选，地址槽（0-5），默认自动选择"},
                            "siemens_address": {"type": "string", "description": "可选，西门子绝对地址（如 I50.6 / Q24.2 / DB200.DBX102.3）"},
                            "area": {"type": "string", "description": "可选，威纶通地址区名"},
                            "reg_type": {"type": "integer", "description": "可选，原始 reg_type"},
                            "address": {"type": "string", "description": "可选，威纶通原始地址串"},
                            "tag": {"type": "string", "description": "可选，PLC 符号标签名"},
                            "device": {"type": "string", "description": "可选，PLC 设备名"},
                            "slots": {"type": "array", "items": {"type": "object"}, "description": "可选，同时修改多个槽位"},
                            "dx": {"type": "integer", "description": "可选，相对原控件水平平移像素"},
                            "dy": {"type": "integer", "description": "可选，相对原控件垂直平移像素"},
                            "left": {"type": "integer", "description": "可选，绝对左边界坐标"},
                            "top": {"type": "integer", "description": "可选，绝对上边界坐标"},
                            "width": {"type": "integer", "description": "可选，新宽度"},
                            "height": {"type": "integer", "description": "可选，新高度"},
                            "limits": {"type": "array", "items": {"type": "number"}, "description": "可选，数值上下限 [设备下限, 设备上限, 输入下限, 输入上限]"},
                            "new_description": {"type": "string", "description": "可选，新控件描述"},
                            "fields": {"type": "object", "description": "可选，任意字段覆盖"},
                        },
                        "required": ["source_offset"],
                    },
                },
            },
            "required": ["items"],
        },
    },
    "hmi_apply_csv": {
        "fn": tool_apply_csv,
        "description": "按 CSV 批量改。列名支持：offset/描述, 文本, 西门子地址/标签, 设备, 设备下限, 设备上限, 输入下限, 输入上限, 新描述。",
        "schema": {
            "type": "object",
            "properties": {
                "file": {"type": "string"},
                "csv_path": {"type": "string", "description": "CSV 绝对路径（UTF-8）"},
            },
            "required": ["csv_path"],
        },
    },
    "hmi_save": {
        "fn": tool_save,
        "description": "把当前修改保存为新工程文件，写盘前自动逐字段回读校验；禁止覆盖原文件。",
        "schema": {
            "type": "object",
            "properties": {
                "file": {"type": "string"},
                "out_path": {"type": "string", "description": "输出文件绝对路径（新文件）"},
            },
            "required": ["out_path"],
        },
    },
    "hmi_verify": {
        "fn": tool_verify,
        "description": "只读自检：解析→重新打包→与原始文件字节比对，确认容器加解密无偏差。",
        "schema": {
            "type": "object",
            "properties": {"file": {"type": "string"}},
            "required": ["file"],
        },
    },
}


# --------------------------------------------------------------------------
# stdio JSON-RPC（自动兼容换行分隔与 Content-Length 两种帧格式）
# --------------------------------------------------------------------------


def _send(payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    out = sys.stdout.buffer
    if _USE_CONTENT_LENGTH:
        out.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii"))
        out.write(body)
    else:
        out.write(body + b"\n")
    out.flush()


def _read() -> dict[str, Any] | None:
    global _USE_CONTENT_LENGTH
    stream = sys.stdin.buffer
    line = stream.readline()
    if not line:
        return None
    if line.lower().startswith(b"content-length:"):
        _USE_CONTENT_LENGTH = True
        length = int(line.split(b":", 1)[1].strip())
        while True:
            header = stream.readline()
            if header in (b"\r\n", b"\n", b""):
                break
        body = stream.read(length)
        return json.loads(body) if body else None
    text = line.strip()
    return json.loads(text) if text else None


def _result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def main() -> int:
    while True:
        try:
            msg = _read()
        except Exception as exc:
            _send(_error(None, -32700, f"解析失败: {exc}"))
            continue
        if msg is None:
            return 0
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        try:
            if method == "initialize":
                req_ver = params.get("protocolVersion") or PROTOCOL_VERSION
                _send(_result(msg_id, {
                    "protocolVersion": req_ver,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                }))
            elif method in ("notifications/initialized", "initialized"):
                continue
            elif method == "ping":
                _send(_result(msg_id, {}))
            elif method == "tools/list":
                _send(_result(msg_id, {
                    "tools": [
                        {"name": name, "description": spec["description"], "inputSchema": spec["schema"]}
                        for name, spec in TOOLS.items()
                    ]
                }))
            elif method == "tools/call":
                name = params.get("name")
                args = params.get("arguments") or {}
                spec = TOOLS.get(name)
                if spec is None:
                    _send(_error(msg_id, -32601, f"未知工具: {name}"))
                    continue
                try:
                    data = spec["fn"](args)
                    text = json.dumps(data, ensure_ascii=False, indent=2)
                    _send(_result(msg_id, {"content": [{"type": "text", "text": text}], "isError": False}))
                except (DocumentError, KeyError, ValueError, OSError) as exc:
                    _send(_result(msg_id, {
                        "content": [{"type": "text", "text": f"错误: {exc}"}],
                        "isError": True,
                    }))
            elif msg_id is not None:
                _send(_error(msg_id, -32601, f"未知方法: {method}"))
        except Exception as exc:
            if msg_id is not None:
                _send(_error(msg_id, -32603, f"内部错误: {type(exc).__name__}: {exc}"))


if __name__ == "__main__":
    raise SystemExit(main())

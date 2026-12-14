"""画面空间布局分析：将窗口内所有文字、指示灯、按钮、数值元件整理为带邻近文字与颜色的语义地图。"""

from __future__ import annotations

import math
from typing import Any

from .anchor import Widget
from .assets import PictureColorResolver
from .io_table import REG_TO_SIEMENS_AREA, eb_to_siemens
from .objects import PART_TEXT


def _rect_info(rect: tuple[int, int, int, int] | None) -> dict[str, int] | None:
    if rect is None:
        return None
    l, t, r, b = rect
    return {
        "left": l,
        "top": t,
        "right": r,
        "bottom": b,
        "w": r - l,
        "h": b - t,
        "cx": (l + r) // 2,
        "cy": (t + b) // 2,
    }


def _find_nearby_texts(
    target_rect: dict[str, int],
    text_items: list[dict[str, Any]],
    max_dist: float = 220.0,
) -> dict[str, list[dict[str, Any]]]:
    """按上/下/左/右四个方向寻找离控件最近的说明文字（供 AI 依据文字和工位标题匹配变量）。"""
    dirs: dict[str, list[tuple[float, dict[str, Any]]]] = {
        "above": [],
        "below": [],
        "left": [],
        "right": [],
    }
    tx, ty = target_rect["cx"], target_rect["cy"]

    for item in text_items:
        r = item["rect"]
        if r is None:
            continue
        cx, cy = r["cx"], r["cy"]
        dx = cx - tx
        dy = cy - ty
        # 计算矩形边缘最小距离（比中心距更适合宽文字标签）
        gap_x = max(0, max(target_rect["left"] - r["right"], r["left"] - target_rect["right"]))
        gap_y = max(0, max(target_rect["top"] - r["bottom"], r["top"] - target_rect["bottom"]))
        edge_dist = math.hypot(gap_x, gap_y)
        if edge_dist > max_dist:
            continue

        # 方向归类
        if abs(dx) >= abs(dy):
            direction = "right" if dx > 0 else "left"
            # 同行优先加权
            aligned = not (r["bottom"] < target_rect["top"] - 12 or r["top"] > target_rect["bottom"] + 12)
            score = edge_dist * (0.5 if aligned else 1.2)
        else:
            direction = "below" if dy > 0 else "above"
            # 同列优先加权
            aligned = not (r["right"] < target_rect["left"] - 16 or r["left"] > target_rect["right"] + 16)
            score = edge_dist * (0.5 if aligned else 1.2)

        dirs[direction].append((
            score,
            {
                "text": item["text"],
                "dist": round(edge_dist, 1),
                "dx": dx,
                "dy": dy,
            },
        ))

    out: dict[str, list[dict[str, Any]]] = {}
    for d, arr in dirs.items():
        if arr:
            arr.sort(key=lambda x: x[0])
            out[d] = [x[1] for x in arr[:3]]
    return out


def _slot_summary(w: Widget) -> list[dict[str, Any]]:
    out = []
    for i, s in enumerate(w.slots):
        if not (s.device_name or s.tag_name or (s.address_str and s.address_str != "0")):
            continue
        item: dict[str, Any] = {
            "slot": i,
            "device": s.device_name,
            "reg_type": s.reg_type,
            "area": REG_TO_SIEMENS_AREA.get(s.reg_type, ""),
            "address": s.address_str,
        }
        siemens = eb_to_siemens(s.reg_type, s.address_str)
        if siemens:
            item["siemens"] = siemens
        if s.tag_name:
            item["tag"] = s.tag_name
        out.append(item)
    return out


def build_window_layout(
    window_title: str,
    widgets: list[Widget],
    color_resolver: PictureColorResolver | None = None,
    *,
    include_texts: bool = True,
    part_types: set[int] | None = None,
) -> dict[str, Any]:
    """构建整页画面的空间语义地图。"""
    text_items: list[dict[str, Any]] = []
    for w in widgets:
        if w.part_type == PART_TEXT:
            txt = (w.labels[0] if w.labels else "") or w.description
            txt = txt.strip()
            if txt:
                text_items.append({
                    "offset": hex(w.offset),
                    "text": txt,
                    "rect": _rect_info(w.rect),
                })

    # 同时把带明显标题文字的控件（如某些按钮/面板上的文字）保留在各控件自身的 labels 中
    controls: list[dict[str, Any]] = []
    for w in widgets:
        if w.part_type == PART_TEXT:
            continue
        if part_types is not None and w.part_type not in part_types:
            continue
        rinfo = _rect_info(w.rect)
        # 过滤掉纯空字符串标签，保留有效状态文字
        clean_labels = [t.strip() for t in w.labels if t and t.strip()]
        # 去重保持顺序（例如开/开 -> ['开']）
        unique_labels = list(dict.fromkeys(clean_labels))

        entry: dict[str, Any] = {
            "offset": hex(w.offset),
            "part_type": f"0x{w.part_type:02X}",
            "type_name": w.type_name,
            "description": w.description,
            "labels": unique_labels,
            "rect": rinfo,
            "slots": _slot_summary(w),
        }
        if color_resolver is not None:
            col = color_resolver.resolve(w.pic_guid, w.state_colors)
            if col is not None:
                entry["appearance"] = col
        if rinfo is not None and text_items:
            nearby = _find_nearby_texts(rinfo, text_items)
            if nearby:
                entry["nearby_texts"] = nearby
        if w.limits is not None:
            entry["limits"] = list(w.limits)
        controls.append(entry)

    # 按从上到下、从左到右排序，方便 AI 按工位顺序阅读
    controls.sort(key=lambda c: (c["rect"]["top"] if c["rect"] else 99999, c["rect"]["left"] if c["rect"] else 99999))
    text_items.sort(key=lambda t: (t["rect"]["top"] if t["rect"] else 99999, t["rect"]["left"] if t["rect"] else 99999))

    type_counts: dict[str, int] = {}
    for c in controls:
        k = f"{c['part_type']}({c['type_name']})"
        type_counts[k] = type_counts.get(k, 0) + 1

    res: dict[str, Any] = {
        "window": window_title,
        "text_count": len(text_items),
        "control_count": len(controls),
        "type_counts": type_counts,
        "controls": controls,
    }
    if include_texts:
        res["texts"] = text_items
    return res

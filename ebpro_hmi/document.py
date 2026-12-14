"""工程文档：按需定位控件 → 记录字段跨度改写 → 保存并自校验。

保存闸门：
    1. 未修改时，重新打包必须与原始文件逐字节一致；
    2. 有修改时，只替换登记过的字段跨度，其余字节原样保留；
    3. 写盘前用新流重新定位被改控件，逐字段比对必须等于期望值。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field as dc_field
from typing import Any, Iterable

from . import anchor, container
from .anchor import Widget
from .fields import Field, apply_patches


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
        elif container.pack(self.stream, self.info) != self.raw:
            raise DocumentError("未修改但重新打包与原始文件不一致，已中止")

        out = container.pack(new_stream, self.info)
        with open(out_path, "wb") as f:
            f.write(out)
        return {
            "out_path": out_path,
            "bytes": len(out),
            "changed_widgets": len(self.edits),
            "changed_fields": sum(len(e.fields) for e in self.edits.values()),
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

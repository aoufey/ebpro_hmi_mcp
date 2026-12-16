"""字段跨度改写层。

EBPro 的 CArchive 是纯顺序流，任何位置插入/删除字节都不会影响其它结构（MFC 只按索引引用对象，
不存绝对偏移）。因此"改字段"可以统一做成：

1. 解析时把每个可编辑字段的 [start, end) 字节跨度记录下来，并记住它的编码方式；
2. 修改时只登记 `路径 -> 新值`；
3. 保存时按跨度从后往前替换，其余字节原样保留。

这样既不会因为重新序列化而破坏未知字段，也能安全地做"未修改时字节完全一致"的校验。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

CSTRINGW_MAGIC = b"\xff\xfe\xff"

# 编码方式
CODEC_CSTRINGW = "cstringw"  # MFC CStringW: FF FE FF + u8/u16 字符数 + UTF-16LE
CODEC_WSTRING = "wstring"  # std::wstring: u16 UTF-8 字节数 + UTF-8
CODEC_F64X4 = "f64x4"  # 4 × f64 (范围上下限)
CODEC_U8 = "u8"  # 单字节枚举/位数字段（资料格式、小数点位数、寄存器区码…）
CODEC_U16 = "u16"  # 16 位无符号整数（功能键目标窗口号等）
CODEC_U32 = "u32"  # 32 位无符号整数（tag_type 等）
CODEC_I32 = "i32"  # 32 位有符号整数（控件坐标 / 尺寸）


class FieldError(ValueError):
    pass


def encode_cstring_w(s: str) -> bytes:
    if not s:
        return b"\x00"
    raw = s.encode("utf-16-le", errors="surrogatepass")
    n = len(raw) // 2
    out = bytearray(CSTRINGW_MAGIC)
    if n < 0xFF:
        out.append(n)
    elif n < 0xFFFF:
        out += struct.pack("<H", n)
    else:
        raise FieldError(f"CStringW 过长: {n} 字符")
    return bytes(out) + raw


def encode_std_wstring(s: str) -> bytes:
    raw = s.encode("utf-8", errors="surrogateescape") if s else b""
    if len(raw) >= 0xFFFF:
        raise FieldError(f"std::wstring 过长: {len(raw)} 字节")
    return struct.pack("<H", len(raw)) + raw


def encode_f64x4(values: Sequence[float]) -> bytes:
    if len(values) != 4:
        raise FieldError(f"f64x4 需要 4 个数值, 收到 {len(values)}")
    return b"".join(struct.pack("<d", float(v)) for v in values)


@dataclass
class Field:
    """原流中的一个可编辑字段。"""

    path: str
    start: int
    end: int
    codec: str
    value: Any

    def encode(self, value: Any) -> bytes:
        if self.codec == CODEC_CSTRINGW:
            if not isinstance(value, str):
                raise FieldError(f"{self.path}: 需要字符串")
            return encode_cstring_w(value)
        if self.codec == CODEC_WSTRING:
            if not isinstance(value, str):
                raise FieldError(f"{self.path}: 需要字符串")
            return encode_std_wstring(value)
        if self.codec == CODEC_F64X4:
            return encode_f64x4(value)
        if self.codec == CODEC_U8:
            iv = int(value)
            if not (0 <= iv <= 255):
                raise FieldError(f"{self.path}: 需要 0..255 的整数, 收到 {value!r}")
            return bytes([iv])
        if self.codec == CODEC_U16:
            iv = int(value)
            if not (0 <= iv <= 0xFFFF):
                raise FieldError(f"{self.path}: 需要 0..65535 的整数, 收到 {value!r}")
            return struct.pack("<H", iv)
        if self.codec == CODEC_U32:
            iv = int(value)
            if not (0 <= iv <= 0xFFFFFFFF):
                raise FieldError(f"{self.path}: 需要 0..0xFFFFFFFF 的整数, 收到 {value!r}")
            return struct.pack("<I", iv)
        if self.codec == CODEC_I32:
            return struct.pack("<i", int(value))
        raise FieldError(f"{self.path}: 未知编码 {self.codec}")


def apply_patches(stream: bytes, patches: Iterable[tuple[int, int, bytes]]) -> bytes:
    """按 [start, end) 跨度替换字节，自动从后往前应用以保持前面偏移有效。"""
    ordered = sorted(patches, key=lambda p: p[0], reverse=True)
    last_start = len(stream)
    out = bytearray(stream)
    for start, end, data in ordered:
        if not (0 <= start <= end <= len(stream)):
            raise FieldError(f"跨度越界: [{start}, {end}) 总长 {len(stream)}")
        if end > last_start:
            raise FieldError(f"跨度重叠: [{start}, {end}) 与后一个字段")
        out[start:end] = data
        last_start = start
    return bytes(out)

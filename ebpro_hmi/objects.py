"""EBPro 控件对象反序列化（只读解析 + 字段跨度记录）。

覆盖范围:
    CDrawObject  : 几何图形 (obj_type 2..10)
    CPartObject  : 全部交互/显示控件 (part_type)
    内嵌对象     : CPointObject / CCharDouble / CDataBlock / CTrendLimit

解析严格按线上格式顺序消费字节，遇到未知类型立即报错并给出类型码与偏移——
绝不"猜"，因为 CArchive 没有长度前缀，一旦错位后面全废。

可编辑字段（描述 / 设备名 / 地址 / 标签 / 范围上下限）在读取时登记到 `fields`，
保存时按跨度原位替换，未修改的字节一个都不动。
"""

from __future__ import annotations

from dataclasses import dataclass, field as dc_field
from typing import Any

from .carchive import CArchiveError, Reader
from .fields import CODEC_CSTRINGW, CODEC_F64X4, CODEC_I32, CODEC_U8, CODEC_U16, CODEC_U32, CODEC_WSTRING, Field

# ---- CPartObject 控件类型码 ----
PART_TEXT = 0x15
PART_PICTURE = 0x16
PART_BIT_LAMP = 0x17
PART_WORD_LAMP = 0x18
PART_BIT_SWITCH = 0x19
PART_WORD_SET = 0x1A
PART_TOGGLE_SWITCH = 0x1B
PART_MULTI_STATE_SWITCH = 0x1C
PART_NUMERIC_INPUT = 0x1D
PART_NUMERIC_DISPLAY = 0x1E
PART_ASCII_INPUT = 0x1F
PART_ASCII_DISPLAY = 0x20
PART_FUNCTION_KEY = 0x21
PART_INDIRECT_WINDOW = 0x24
PART_SLIDER = 0x25
PART_ALARM_DISPLAY = 0x26
PART_TREND_DISPLAY = 0x29
PART_HISTORY_DISPLAY = 0x2B
PART_BAR_GRAPH = 0x2E
PART_ALARM_BAR = 0x30
PART_EVENT_DISPLAY = 0x32
PART_HISTORY_DATA = 0x39
PART_SLIDER_WTK = 0x3D
PART_OPTION_LIST = 0x40
PART_RECIPE_VIEW = 0x43

PART_TYPE_NAMES: dict[int, str] = {
    0x15: "文字",
    0x16: "位图",
    0x17: "位状态指示灯",
    0x18: "字状态指示灯",
    0x19: "位状态切换开关",
    0x1A: "字状态设定",
    0x1B: "交替型切换开关",
    0x1C: "多状态切换开关",
    0x1D: "数值输入",
    0x1E: "数值显示",
    0x1F: "ASCII 输入",
    0x20: "ASCII 显示",
    0x21: "功能键",
    0x23: "动画",
    0x24: "间接窗口",
    0x25: "滑动开关(旧)",
    0x26: "报警显示",
    0x29: "趋势图",
    0x2A: "仪表",
    0x2B: "历史数据显示",
    0x2C: "标题栏",
    0x2D: "窗口背景",
    0x2E: "柱状图",
    0x2F: "直接窗口",
    0x30: "报警条",
    0x32: "事件显示",
    0x34: "表格",
    0x39: "历史数据",
    0x3D: "滑动开关",
    0x40: "选项列表",
    0x43: "配方视图",
    0x48: "操作记录打印机",
    0x5E: "系统对象",
}


class UnknownObjectClass(CArchiveError):
    """遇到未实现的 CObject 派生类。"""


# --------------------------------------------------------------------------
# 字段记录辅助
# --------------------------------------------------------------------------


class FieldReader:
    """包一层 Reader，顺带把可编辑字段的字节跨度登记进 fields。"""

    def __init__(self, ar: Reader, fields: list[Field] | None = None, prefix: str = "") -> None:
        self.ar = ar
        self.fields: list[Field] = fields if fields is not None else []
        self.prefix = prefix

    def sub(self, prefix: str, fields: list[Field]) -> "FieldReader":
        return FieldReader(self.ar, fields, prefix)

    def cstring(self, name: str) -> str:
        start = self.ar.pos
        value = self.ar.read_cstring()
        self.fields.append(Field(self.prefix + name, start, self.ar.pos, CODEC_CSTRINGW, value))
        return value

    def wstring(self, name: str) -> str:
        start = self.ar.pos
        value = self.ar.read_std_wstring()
        self.fields.append(Field(self.prefix + name, start, self.ar.pos, CODEC_WSTRING, value))
        return value

    def f64x4(self, name: str) -> tuple[float, float, float, float]:
        start = self.ar.pos
        value = (self.ar.read_f64(), self.ar.read_f64(), self.ar.read_f64(), self.ar.read_f64())
        self.fields.append(Field(self.prefix + name, start, self.ar.pos, CODEC_F64X4, value))
        return value

    def u8(self, name: str) -> int:
        start = self.ar.pos
        value = self.ar.read_u8()
        self.fields.append(Field(self.prefix + name, start, self.ar.pos, CODEC_U8, value))
        return value

    def u16(self, name: str) -> int:
        start = self.ar.pos
        value = self.ar.read_u16()
        self.fields.append(Field(self.prefix + name, start, self.ar.pos, CODEC_U16, value))
        return value

    def u32(self, name: str) -> int:
        start = self.ar.pos
        value = self.ar.read_u32()
        self.fields.append(Field(self.prefix + name, start, self.ar.pos, CODEC_U32, value))
        return value

    def i32(self, name: str) -> int:
        start = self.ar.pos
        value = self.ar.read_i32()
        self.fields.append(Field(self.prefix + name, start, self.ar.pos, CODEC_I32, value))
        return value


# --------------------------------------------------------------------------
# PLC 地址 (wtk::PlcAddress)
# --------------------------------------------------------------------------


@dataclass
class WtkPlcAddress:
    plc_name: str = "Local HMI"
    reg_code: int = 8
    address: str = "0"
    is_tag: int = 0
    tag_name: str = ""
    flag_28: int = 0
    flag_29: int = 0
    flag_32: int = 0
    extra_u16: int | None = None

    @classmethod
    def read_from(cls, ar: Reader, has_extra_u16: bool = False) -> "WtkPlcAddress":
        plc_name = ar.read_std_wstring()
        reg_code = ar.read_u8()
        address = ar.read_std_wstring()
        is_tag = ar.read_u8()
        tag_name = ar.read_std_wstring()
        flag_28 = ar.read_u8()
        flag_29 = ar.read_u8()
        flag_32 = ar.read_u8()
        extra = ar.read_u16() if has_extra_u16 else None
        return cls(plc_name, reg_code, address, is_tag, tag_name, flag_28, flag_29, flag_32, extra)


# --------------------------------------------------------------------------
# 控件地址槽
# --------------------------------------------------------------------------


@dataclass
class Slot:
    """CPartObject 的一个地址槽（共 6 个）。"""

    device_name: str = ""
    reg_type: int = 0
    address_str: str = ""
    data_width: int = 0
    addr_aux: int = 0
    tag_type: int = 0
    tag_name: str = ""
    user_flag: int = 0
    index_reg: int = 0

    @property
    def is_tag(self) -> bool:
        return self.tag_type == 2 or self.tag_name.startswith("VAR:")


# --------------------------------------------------------------------------
# 简单内嵌对象
# --------------------------------------------------------------------------


class CObjectBase:
    class_name = ""
    schema = 1

    def __init__(self) -> None:
        self.fields: list[Field] = []
        self.span: tuple[int, int] = (0, 0)

    def read_from(self, fr: FieldReader, prefix: str) -> None:  # pragma: no cover - 子类实现
        raise NotImplementedError


class COpaqueObject(CObjectBase):
    """结构未知的控件（EBPro 的 wtk 复合控件）。

    这类控件没有公开的长度前缀，EBPro 同一套引擎解析；本工具通过"边界扫描"确定其
    字节范围后整块原样保留，既能继续往后解析，又绝不可能改坏它。
    """

    def __init__(self, class_name: str, part_type: int, body_start: int, body_end: int) -> None:
        super().__init__()
        self.class_name = class_name
        self.part_type = part_type
        self.body_start = body_start
        self.body_end = body_end
        self.description = ""

    @property
    def type_name(self) -> str:
        return f"复合控件0x{self.part_type:02X}(只读)"


class CPointObject(CObjectBase):
    class_name = "CPointObject"

    def __init__(self) -> None:
        super().__init__()
        self.x = 0
        self.y = 0

    def read_from(self, fr: FieldReader, prefix: str) -> None:
        self.x = fr.ar.read_i32()
        self.y = fr.ar.read_i32()


class CCharDouble(CObjectBase):
    class_name = "CCharDouble"

    def __init__(self) -> None:
        super().__init__()
        self.data = b""

    def read_from(self, fr: FieldReader, prefix: str) -> None:
        self.data = fr.ar.read_byte_vec()

    @property
    def text(self) -> str:
        return self.data.decode("utf-8", errors="replace")


class CTrendLimit(CObjectBase):
    class_name = "CTrendLimit"

    def __init__(self) -> None:
        super().__init__()
        self.comment = ""

    def read_from(self, fr: FieldReader, prefix: str) -> None:
        ar = fr.ar
        ar.read_u8()
        ar.read_cstring()
        ar.read_u8()
        ar.read_cstring()
        self.comment = ar.read_cstring()
        ar.read_u8()
        if ar.archive_version >= 0x78:
            ar.read_u16()
        ar.read_u8()
        ar.read_u8()


class CDataBlock(CObjectBase):
    class_name = "CDataBlock"

    def __init__(self) -> None:
        super().__init__()
        self.comment = ""

    def read_from(self, fr: FieldReader, prefix: str) -> None:
        ar = fr.ar
        ar.read_cstring()
        ar.read_u8()
        ar.read_cstring()
        self.comment = ar.read_cstring()
        ar.read_u8()
        if ar.archive_version >= 0x78:
            ar.read_u16()
        ar.read_u8()
        ar.read_bytes(4)
        ar.read_u32()
        ar.read_f64()
        ar.read_f64()
        ar.read_u8()
        if ar.archive_version >= 0x2B:
            ar.read_cstring()
            ar.read_u8()
            ar.read_cstring()
            ar.read_u8()
            ar.read_cstring()
            if ar.archive_version >= 0x78:
                ar.read_u16()
                ar.read_u8()
            ar.read_u8()
            ar.read_u8()
            ar.read_u8()


# --------------------------------------------------------------------------
# CBaseObject::Serialize 公共段
# --------------------------------------------------------------------------

STATE_LABEL_NO_PTS = {0x25, 0x26, 0x29, 0x2E, 0x30, 0x32, 0x35, 0x3D, 0x3F, 0x43}
STATE_LABEL_NO_FSIZE = {0x1D, 0x1E, 0x1F, 0x20, 0x25, 0x29, 0x2E, 0x35, 0x3B, 0x3D, 0x50}
CUSTOM_STATE_VAL_TYPES = (0x18, 0x1A, 0x1C, 0x23, 0x40)


def state_label_count(obj_type: int, state_count: int) -> int:
    if obj_type in (0x25, 0x43):
        return 6
    if obj_type in (0x26, 0x30, 0x32):
        return 11
    if obj_type == 0x29:
        return 67
    if obj_type == 0x2E:
        return 10
    if obj_type == 0x35:
        return 24
    if obj_type == 0x39:
        return 256
    if obj_type in (0x3D, 0x3F):
        return 5
    if obj_type == 0x1D:
        return 4
    return max(1, state_count)


@dataclass
class StateLabel:
    text: str = ""
    font_name: str = "Arial"
    font_size: int = 16
    label_x: int = 0
    label_y: int = 0
    text_color: int = 0
    align: int = 1
    style_flags: int = 0
    charset_aux: int = 0


@dataclass
class CBaseObjectData:
    obj_type: int = 4
    seq_index: int = 0
    state_count: int = 1
    aux_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    rect: tuple[int, int, int, int] = (0, 0, 100, 40)
    fill_lock_flags: int = 1
    state_colors: list[tuple[int, int]] = dc_field(default_factory=list)
    marker_or_col212: int = 0xFFFFFFFF
    state_labels: list[StateLabel] = dc_field(default_factory=list)
    pic_guid: bytes = b""
    pic_index: int = 0

    @classmethod
    def read_from(cls, fr: FieldReader, use_label_lib: int = 0) -> "CBaseObjectData":
        ar = fr.ar
        inst = cls()
        inst.obj_type = ar.read_u8()
        inst.seq_index = fr.u32("seq_index")
        inst.state_count = ar.read_u16()
        ar.read_u32()  # aux_136
        inst.aux_rect = (ar.read_i32(), ar.read_i32(), ar.read_i32(), ar.read_i32())
        ar.read_u32()  # aux_156
        inst.rect = (
            fr.i32("rect.left"),
            fr.i32("rect.top"),
            fr.i32("rect.right"),
            fr.i32("rect.bottom"),
        )
        inst.fill_lock_flags = ar.read_u8()
        for _ in range(3):  # state_colors (BGR COLORREF pairs)
            c1 = ar.read_u32()
            c2 = ar.read_u32()
            inst.state_colors.append((c1, c2))
        inst.marker_or_col212 = ar.read_u32()
        for _ in range(3):  # patterns
            ar.read_u8()
            ar.read_u32()
        ar.read_bytes(3)  # line_attrs

        # 第 13 步: label_lib_pts
        if inst.obj_type == 0x39:
            pt_cnt = 256 if ar.archive_version >= 0x33 else 0
            ar.read_bytes(pt_cnt * 8)
        elif inst.obj_type not in STATE_LABEL_NO_PTS and use_label_lib == 1:
            mult = 24 if ar.archive_version >= 0x34 else 8
            ar.read_bytes(min(256, mult * inst.state_count) * 8)

        # 第 14 步: state_labels
        for idx in range(state_label_count(inst.obj_type, inst.state_count)):
            text = fr.cstring(f"label{idx}")
            font_name = ar.read_cstring()
            fsize = ar.read_u8()
            lx = fr.i32(f"label{idx}.lx")
            ly = fr.i32(f"label{idx}.ly")
            tcol = ar.read_u32()
            align = ar.read_u8()
            style = ar.read_u8()
            cset = ar.read_u8()
            inst.state_labels.append(StateLabel(text, font_name, fsize, lx, ly, tcol, align, style, cset))

        # 第 15 步: label_lib_fsizes
        if use_label_lib == 1 and inst.obj_type not in STATE_LABEL_NO_FSIZE and ar.archive_version >= 0x1F:
            mult = 24 if ar.archive_version >= 0x34 else 8
            ar.read_bytes(min(256, mult * inst.state_count))

        # 第 16 步: 刻度属性
        if inst.obj_type == 10:
            ar.read_bytes(3)

        # 第 17 步: 图片组句柄
        inst.pic_guid = ar.read_guid()
        inst.pic_index = ar.read_u32()

        # 第 18 步: shape_params
        ar.read_bytes(16)

        # 第 19 步: custom_state_vals
        if inst.obj_type in CUSTOM_STATE_VAL_TYPES:
            vcnt = ar.read_u16()
            if vcnt != 0:
                ar.read_bytes(512 * 9)

        # 第 20 步: 内嵌 CObList
        if inst.obj_type in (3, 8, 9, 0x23, 0x44):
            read_coblist(fr, "points")
        if inst.obj_type == 0x3B:
            read_coblist(fr, "extra")
        if inst.obj_type == 0x35:
            read_coblist(fr, "blocks")
        if inst.obj_type == 0x29 and ar.archive_version >= 0x1D:
            read_coblist(fr, "trend_limits")
        return inst


# --------------------------------------------------------------------------
# CDrawObject
# --------------------------------------------------------------------------


class CDrawObject(CObjectBase):
    class_name = "CDrawObject"

    def __init__(self) -> None:
        super().__init__()
        self.base = CBaseObjectData()
        self.object_kind = "图形"

    def read_from(self, fr: FieldReader, prefix: str) -> None:
        ar = fr.ar
        self.base = CBaseObjectData.read_from(fr, use_label_lib=0)
        if 2 <= self.base.obj_type <= 10 and (
            self.base.marker_or_col212 == 0xFFFFFFFF or ar.archive_version >= 0xCC
        ):
            tail_ver = ar.read_u16()
            dyn_flags = ar.read_u16()
            ar.read_u8()
            WtkPlcAddress.read_from(ar, has_extra_u16=False)
            if tail_ver >= 2 and (dyn_flags & 1) != 0:
                ar.read_bytes(4)


# --------------------------------------------------------------------------
# CPartObject
# --------------------------------------------------------------------------


class CPartObject(CObjectBase):
    class_name = "CPartObject"

    def __init__(self) -> None:
        super().__init__()
        self.part_type = 0
        self.is_wtk_object = False
        self.description = ""
        self.slots: list[Slot] = [Slot() for _ in range(6)]
        self.use_label_lib = 0
        self.label_lib_name = ""
        self.ctrl_flags: tuple[int, int, int] = (0, 0, 0)
        self.sub_modes: tuple[int, int, int] = (0, 0, 0)
        self.ext_flags: tuple[int, int, int, int] = (0, 0, 0, 0)
        self.kbd_params: tuple[int, int, int] = (0, 0, 0)
        self.type_params: dict[str, Any] = {}
        self.base = CBaseObjectData()

    @property
    def type_name(self) -> str:
        return PART_TYPE_NAMES.get(self.part_type, f"未知类型0x{self.part_type:02X}")

    # ---- 入口 ----

    def read_from(self, fr: FieldReader, prefix: str) -> None:
        ar = fr.ar
        self.part_type = ar.read_u8()
        if self.part_type in (PART_SLIDER, PART_SLIDER_WTK):
            # 老格式与 wtk 格式都用 0x25/0x3D；老格式紧跟 CStringW 描述 (FF FE FF)
            if ar.remaining >= 3 and ar.peek(3) == b"\xff\xfe\xff":
                self.is_wtk_object = False
                self._read_standard(fr, prefix)
                return
            self.is_wtk_object = True
            if self.part_type == PART_SLIDER:
                self._read_wtk_0x25(fr)
            else:
                self._read_wtk_0x3d(fr)
            return
        if self.part_type == 0x48:
            self.is_wtk_object = True
            self._read_wtk_0x48(fr)
            return
        if self.part_type == 0x5E:
            self.is_wtk_object = True
            self._read_wtk_0x5e(fr)
            return
        self.is_wtk_object = False
        self._read_standard(fr, prefix)

    # ---- wtk 专用分支（暂不开放字段编辑，只精确跳读） ----

    @staticmethod
    def _read_eb_mini_header(ar: Reader) -> None:
        eb_ver = ar.read_u16()
        ar.read_u16()
        ar.read_std_wstring()
        if eb_ver >= 2:
            vmode = ar.read_u8()
            WtkPlcAddress.read_from(ar, has_extra_u16=(vmode & 1) != 0)
        if eb_ver >= 4:
            ar.read_u8()
            ar.read_std_wstring()
            ar.read_u16()
            ar.read_std_wstring()
            ar.read_u32()
        elif eb_ver == 3:
            ar.read_std_wstring()
            ar.read_u8()

    def _read_wtk_0x25(self, fr: FieldReader) -> None:
        ar = fr.ar
        ar.read_u16()  # wtk_ver
        base_ver = ar.read_u16()
        self._read_eb_mini_header(ar)
        ar.read_bytes(8)  # rect
        ar.read_bytes(155 if base_ver >= 6 else 143)
        WtkPlcAddress.read_from(ar)
        WtkPlcAddress.read_from(ar)
        ar.read_bytes(47)
        ar.read_f64()
        ar.read_f64()
        ar.read_f64()
        ar.read_f64()
        ar.read_f64()
        ar.read_f64()
        suffix = ar.read_bytes(94)
        WtkPlcAddress.read_from(ar, has_extra_u16=(suffix[-1] & 1) != 0)
        if base_ver >= 6:
            ar.read_bytes(9)

    def _read_wtk_0x3d(self, fr: FieldReader) -> None:
        ar = fr.ar
        wver = ar.read_u16()
        bver = ar.read_u16()
        self._read_eb_mini_header(ar)
        ar.read_bytes(8)  # rect
        ar.read_bytes(155 if bver >= 6 else 143)
        WtkPlcAddress.read_from(ar)
        WtkPlcAddress.read_from(ar)
        ar.read_bytes(6)
        ar.read_f64()
        ar.read_f64()
        ar.read_f64()
        ar.read_f64()
        ar.read_u8()
        ar.read_bytes(16)
        ar.read_guid()
        ar.read_u32()
        _read_pic_scale_vec(ar)
        lim_vis = ar.read_u8()
        WtkPlcAddress.read_from(ar, has_extra_u16=(lim_vis & 1) != 0)
        WtkPlcAddress.read_from(ar, has_extra_u16=False)
        ar.read_bytes(3 if wver >= 3 else (2 if wver == 2 else 1))

    def _read_wtk_0x48(self, fr: FieldReader) -> None:
        ar = fr.ar
        ar.read_u16()
        self._read_eb_mini_header(ar)
        ar.read_bytes(3)
        col_cnt = ar.read_u32()
        for _ in range(col_cnt):
            ar.read_u16()
            ar.read_u8()
            ar.read_std_wstring()
            ar.read_bytes(5)
        fver = ar.read_u16()
        ar.read_u8()
        WtkPlcAddress.read_from(ar, has_extra_u16=False)
        WtkPlcAddress.read_from(ar, has_extra_u16=False)
        for _ in range(3):
            ar.read_u16()
            ar.read_u8()
            ar.read_std_wstring()
            ar.read_std_wstring()
        ar.read_bytes(5)
        ar.read_u16()
        ar.read_u16()
        ar.read_std_wstring()
        ar.read_u8()
        if fver >= 2:
            ar.read_u8()

    def _read_wtk_0x5e(self, fr: FieldReader) -> None:
        ar = fr.ar
        ar.read_u16()
        self._read_eb_mini_header(ar)
        ar.read_u16()
        ar.read_guid()
        ar.read_u16()
        ar.read_std_wstring()
        ar.read_bytes(31)

    # ---- 标准控件 ----

    def _read_common_header(self, fr: FieldReader) -> None:
        ar = fr.ar
        ver = ar.archive_version
        self.description = fr.cstring("description")
        if ver >= 0x5A:
            fr.u8("op_log_enabled")  # b_420: 操作记录启用 1/0
        if 0x14B <= ver < 0x1B0:
            ar.read_u8()
            fr.cstring("security_str1")
        elif ver >= 0x1B0:
            fr.u8("op_log_source")  # security_flags: 操作记录描述来源 4=元件描述 6=自定义
            fr.wstring("security_str1")
            ar.read_u16()  # security_ver
            fr.wstring("security_str2")
            ar.read_u32()  # security_class_mask

        # 注意顺序: 槽 1, 槽 0, 槽 2
        dev1 = fr.cstring("slot1.device_name")
        dev0 = fr.cstring("slot0.device_name")
        dev2 = fr.cstring("slot2.device_name")
        self.slots[0].device_name = dev0
        self.slots[1].device_name = dev1
        self.slots[2].device_name = dev2

        if ver >= 0x38:
            ar.read_guid()
            ar.read_u32()

        for i in range(3):
            self.slots[i].reg_type = fr.u8(f"slot{i}.reg_type")
        for i in range(3):
            self.slots[i].address_str = fr.cstring(f"slot{i}.address")
        for i in range(3):
            self.slots[i].data_width = fr.u8(f"slot{i}.data_width")
        for i in range(3):
            self.slots[i].addr_aux = ar.read_u8()

        ar.read_u8()  # lamp_bit_packed
        self.ctrl_flags = (ar.read_u8(), ar.read_u8(), ar.read_u8())
        self.sub_modes = (ar.read_u16(), ar.read_u16(), ar.read_u16())

        if ver >= 0xA6:
            _read_pic_scale_vec(ar)

        self.use_label_lib = ar.read_u32()
        self.label_lib_name = ar.read_cstring()

        for i in range(3):
            self.slots[i].tag_type = fr.u32(f"slot{i}.tag_type")
        for i in range(3):
            self.slots[i].tag_name = fr.cstring(f"slot{i}.tag")

        ar.read_bytes(12)
        for i in range(5):
            self.slots[i].user_flag = fr.u8(f"slot{i}.user_flag")
            self.slots[i].index_reg = ar.read_u8()

        ar.read_u8()  # security_touch[0]
        ar.read_u32()
        ar.read_u32()
        ar.read_bytes(4)  # vis_sec_flags
        self.kbd_params = (ar.read_u8(), ar.read_u8(), ar.read_u32())
        ar.read_guid()  # kbd_guid
        self.ext_flags = (ar.read_u8(), ar.read_u8(), ar.read_u8(), ar.read_u8())
        ar.read_u32()
        ar.read_u32()
        ar.read_cstring()  # dev_slot6

    def _read_standard(self, fr: FieldReader, prefix: str) -> None:
        ar = fr.ar
        ver = ar.archive_version
        self._read_common_header(fr)
        t = self.part_type
        tp = self.type_params

        if t == PART_TEXT:
            if ver >= 0x83:
                tver = ar.read_u16()
                tflags = ar.read_u16()
                dyn_mode = ar.read_u8()
                if dyn_mode & 1:
                    WtkPlcAddress.read_from(ar)
                if tflags & 1:
                    ar.read_u16()
                    ar.read_bytes(4)
                if tver >= 3:
                    ar.read_bytes(6)
        elif t == PART_PICTURE:
            if ver >= 0xFB:
                ar.read_u16()
                pflags = ar.read_u16()
                ar.read_u16()
                ar.read_bytes(4)
                if pflags & 1:
                    WtkPlcAddress.read_from(ar)
        elif t in (PART_BIT_LAMP, PART_WORD_LAMP):
            if t == PART_WORD_LAMP:
                ar.read_f64()
            ar.read_u32()  # blink
            ar.read_u8()  # mode
            ar.read_cstring()  # aux_str
            if t == PART_WORD_LAMP and self.sub_modes[0] == 3:
                for k in range(3):
                    fr.cstring(f"lsb{k}.device_name")
                    fr.u8(f"lsb{k}.reg_type")
                    fr.cstring(f"lsb{k}.address")
                    ar.read_u32()
                    fr.cstring(f"lsb{k}.tag")
                ar.read_bytes(2)
            if ver >= 0x1D7 and t in (PART_BIT_LAMP, PART_WORD_LAMP):
                ar.read_u16()
                lf = ar.read_u16()
                if lf & 1:
                    ar.read_guid()
        elif t in (PART_BIT_SWITCH, PART_TOGGLE_SWITCH):
            if ver >= 0x110:
                ar.read_u16()
                sf = ar.read_u16()
                ar.read_u16()
                if sf & 2:
                    ar.read_guid()
        elif t == PART_WORD_SET:
            ar.read_f64()
            ar.read_f64()
            ar.read_f64()
            self.slots[3].device_name = fr.cstring("slot3.device_name")
            self.slots[3].reg_type = fr.u8("slot3.reg_type")
            self.slots[3].address_str = fr.cstring("slot3.address")
            self.slots[3].data_width = fr.u8("slot3.data_width")
            self.slots[3].tag_type = fr.u32("slot3.tag_type")
            self.slots[3].tag_name = fr.cstring("slot3.tag")
            ar.read_u16()
            wf = ar.read_u16()
            if wf & 1:
                WtkPlcAddress.read_from(ar)
                ar.read_bytes(18)
            if wf & 2:
                ar.read_std_string_bytes()
                ar.read_bytes(3)
            if wf & 4:
                ar.read_bytes(2)
            if wf & 8:
                ar.read_bytes(1)
        elif t == PART_MULTI_STATE_SWITCH:
            ar.read_f64()
            ar.read_u32()
            ar.read_u32()
            read_coblist(fr, "options")
            self.slots[3].device_name = fr.cstring("slot3.device_name")
            self.slots[3].reg_type = ar.read_u8()
            self.slots[3].address_str = fr.cstring("slot3.address")
            self.slots[3].data_width = ar.read_u8()
            self.slots[3].addr_aux = ar.read_u8()
            self.slots[3].tag_type = ar.read_u32()
            self.slots[3].tag_name = fr.cstring("slot3.tag")
            if self.kbd_params[2] == 0xFEFE and (self.ctrl_flags[1] & 1):
                self.slots[4].device_name = fr.cstring("slot4.device_name")
                self.slots[4].reg_type = ar.read_u8()
                self.slots[4].address_str = fr.cstring("slot4.address")
                self.slots[4].data_width = ar.read_u8()
                self.slots[4].addr_aux = ar.read_u8()
                self.slots[4].tag_type = ar.read_u32()
                self.slots[4].tag_name = fr.cstring("slot4.tag")
                self.slots[4].index_reg = ar.read_u8()
                self.slots[4].user_flag = ar.read_u8()
            if ver >= 0x1D7:
                ar.read_u16()
                lf = ar.read_u16()
                if lf & 1:
                    ar.read_guid()
        elif t in (PART_NUMERIC_INPUT, PART_NUMERIC_DISPLAY):
            tp["data_format"] = fr.u8("data_format")
            tp["device_frac_digits"] = fr.u8("device_frac_digits")
            tp["int_digits"] = fr.u8("int_digits")
            tp["frac_digits"] = fr.u8("frac_digits")
            tp["limits"] = fr.f64x4("limits")
            self.slots[3].reg_type = fr.u8("slot3.reg_type")
            self.slots[3].address_str = fr.cstring("slot3.address")
            self.slots[3].data_width = fr.u8("slot3.data_width")
            self.slots[3].addr_aux = ar.read_u8()
            self.slots[3].tag_type = fr.u32("slot3.tag_type")
            self.slots[3].tag_name = fr.cstring("slot3.tag")
            ar.read_bytes(3)
            ar.read_u32()
            self.slots[3].device_name = fr.cstring("slot3.device_name")
            self.slots[4].device_name = fr.cstring("slot4.device_name")
            self.slots[4].reg_type = fr.u8("slot4.reg_type")
            self.slots[4].address_str = fr.cstring("slot4.address")
            self.slots[4].data_width = fr.u8("slot4.data_width")
            self.slots[4].addr_aux = ar.read_u8()
            self.slots[4].tag_type = fr.u32("slot4.tag_type")
            self.slots[4].tag_name = fr.cstring("slot4.tag")
            ar.read_u8()
            self.slots[5].device_name = fr.cstring("slot5.device_name")
            self.slots[5].reg_type = fr.u8("slot5.reg_type")
            self.slots[5].address_str = fr.cstring("slot5.address")
            self.slots[5].data_width = fr.u8("slot5.data_width")
            self.slots[5].addr_aux = ar.read_u8()
            self.slots[5].tag_type = fr.u32("slot5.tag_type")
            self.slots[5].tag_name = fr.cstring("slot5.tag")
            self.slots[5].user_flag = ar.read_u8()
            self.slots[5].index_reg = ar.read_u8()
            ar.read_cstring()
            ar.read_cstring()
            if ver >= 0x7B:
                nv = ar.read_u16()
                nf = ar.read_u16()
                parts: list[Any] = []
                if nf & 0x0001:
                    parts.append(("f1", ar.read_u8(), ar.read_u16(), ar.read_u8(), ar.read_std_wstring(), ar.read_std_wstring()))
                if nv >= 2 and (nf & 0x0002):
                    parts.append(("f2", ar.read_u8()))
                if nv >= 3 and (nf & 0x0004):
                    parts.append(("f4", WtkPlcAddress.read_from(ar), ar.read_bytes(17)))
                if nv >= 5 and (nf & 0x0008):
                    cnt8 = ar.read_u32()
                    parts.append(("f8", cnt8, ar.read_bytes(cnt8 * 4)))
                if nv >= 6 and (nf & 0x0010):
                    parts.append(("f10", WtkPlcAddress.read_from(ar)))
                if nv >= 7 and (nf & 0x0020):
                    parts.append(("f20", ar.read_bytes(17)))
                if nv >= 9 and (nf & 0x0080):
                    parts.append(("f80", ar.read_std_wstring()))
                if nv >= 9 and (nf & 0x0100):
                    parts.append(("f100", ar.read_std_wstring()))
                if nv >= 10 and (nf & 0x0200):
                    parts.append(("f200", ar.read_u32()))
                if nv >= 11 and (nf & 0x0400):
                    parts.append(("f400", ar.read_u8()))
                if nv >= 12 and (nf & 0x0800):
                    a1 = WtkPlcAddress.read_from(ar) if (nf & 0x1000) else None
                    a2 = WtkPlcAddress.read_from(ar) if (nf & 0x2000) else None
                    parts.append(("f800", a1, a2))
                if nv >= 13:
                    ar.read_byte_vec()
                tp["num_ext"] = (nv, nf, parts)
        elif t in (PART_ASCII_INPUT, PART_ASCII_DISPLAY):
            if ver >= 0x24:
                self.slots[4].device_name = fr.cstring("slot4.device_name")
                self.slots[4].reg_type = ar.read_u8()
                self.slots[4].address_str = fr.cstring("slot4.address")
                self.slots[4].data_width = ar.read_u8()
                self.slots[4].addr_aux = ar.read_u8()
                self.slots[4].tag_type = ar.read_u32()
                self.slots[4].tag_name = fr.cstring("slot4.tag")
            if ver >= 0x8A:
                av = ar.read_u16()
                af = ar.read_u16()
                if af & 0x01:
                    ar.read_u8()
                if av >= 2 and (af & 0x02):
                    cnt2 = ar.read_u32()
                    ar.read_bytes(cnt2 * 4)
                if av >= 4 and (af & 0x08):
                    ar.read_bytes(9)
                if av >= 5 and (af & 0x10):
                    ar.read_bytes(17)
                if av >= 7 and (af & 0x40):
                    WtkPlcAddress.read_from(ar)
                    ar.read_bytes(24)
                if av >= 8 and (af & 0x80):
                    ar.read_u8()
                if av >= 9 and (af & 0x100):
                    ar.read_std_wstring()
                if av >= 9 and (af & 0x200):
                    ar.read_std_wstring()
                if av >= 10:
                    ar.read_byte_vec()
                tp["ascii_ext"] = (av, af)
        elif t == PART_FUNCTION_KEY:
            fk_act = ar.read_u8()
            fk_sub = ar.read_u8()
            fk_win = fr.u16("fk_win")
            tp["fk_action"] = (fk_act, fk_sub, fk_win)
            fkv = ar.read_u16()
            fkf = ar.read_u16()
            if fkf & 0x01:
                cnt = ar.read_u32()
                ar.read_bytes(cnt * 4)
            if (fkf & 0x02) and fkv >= 2:
                ar.read_u16()
                ar.read_u16()
            if fkv >= 4:
                ar.read_u16()
            if fkv >= 5:
                ar.read_std_wstring()
            if fkv >= 6 and (fkf & 0x08):
                ar.read_byte_vec()
            if fkv >= 7 and (fkf & 0x20):
                ar.read_u16()
                ar.read_u8()
                ar.read_std_wstring()
                ar.read_std_wstring()
                if fkv >= 8:
                    ar.read_u16()
                    ar.read_std_wstring()
                    ar.read_u8()
            tp["fk_ext"] = (fkv, fkf)
        elif t == 0x22:
            ar.read_bytes(32 + 1024)
            if ver >= 0xFA:
                sv = ar.read_u16()
                ar.read_bytes(36 + (1 if sv >= 2 else 0))
        elif t == 0x2F:
            if ver >= 0x7A:
                wv = ar.read_u16()
                wf = ar.read_u16()
                if wf & 0x01:
                    if wf & 0x02:
                        WtkPlcAddress.read_from(ar)
                    else:
                        ar.read_std_wstring()
                    if wv >= 2:
                        if wf & 0x04:
                            WtkPlcAddress.read_from(ar)
                        else:
                            ar.read_std_wstring()
                if wv >= 3 and (wf & 0x08):
                    cnt = ar.read_u32()
                    ar.read_bytes(cnt * 4)
                if wv >= 4:
                    ar.read_u16()
                if wv >= 5:
                    ar.read_std_wstring()
                if wv >= 6 and (wf & 0x10):
                    ar.read_byte_vec()
        elif t == PART_INDIRECT_WINDOW:
            ar.read_u16()
            iwf = ar.read_u16()
            if iwf & 0x02:
                ar.read_bytes(17)
            if iwf & 0x04:
                WtkPlcAddress.read_from(ar)
            if iwf & 0x08:
                ar.read_u32()
            if iwf & 0x20:
                ar.read_u16()
                ar.read_u8()
                ar.read_std_wstring()
                ar.read_std_wstring()
                ar.read_u16()
                ar.read_std_wstring()
                ar.read_u8()
        elif t == PART_BAR_GRAPH:
            tp["data_format"] = ar.read_u8()
            tp["min_val"] = ar.read_f64()
            tp["max_val"] = ar.read_f64()
            for _ in range(5):
                ar.read_f64()
                ar.read_f64()
            ar.read_bytes(5)
        elif t == PART_HISTORY_DISPLAY:
            ar.read_u16()
            ar.read_u16()
            hf = ar.read_u16()
            if hf & 0x01:
                ar.read_u8()
            if hf & 0x08:
                WtkPlcAddress.read_from(ar)
            if hf & 0x10:
                ar.read_u32()
            if hf & 0x40:
                ar.read_u16()
                ar.read_u8()
                ar.read_std_wstring()
                ar.read_std_wstring()
                ar.read_u16()
                ar.read_std_wstring()
                ar.read_u8()
        elif t == PART_OPTION_LIST:
            read_coblist(fr, "options")
            self.slots[3].device_name = fr.cstring("slot3.device_name")
            self.slots[3].reg_type = ar.read_u8()
            self.slots[3].address_str = fr.cstring("slot3.address")
            self.slots[3].tag_name = fr.cstring("slot3.tag")
            self.slots[3].tag_type = ar.read_u32()
            self.slots[3].index_reg = ar.read_u8()
            self.slots[3].user_flag = ar.read_u8()
            self.slots[3].data_width = ar.read_u8()
            if self.ext_flags[0] & 1:
                self.slots[5].device_name = fr.cstring("slot5.device_name")
                self.slots[5].reg_type = ar.read_u8()
                self.slots[5].address_str = fr.cstring("slot5.address")
                self.slots[5].tag_name = fr.cstring("slot5.tag")
                self.slots[5].tag_type = ar.read_u32()
                self.slots[5].index_reg = ar.read_u8()
                self.slots[5].user_flag = ar.read_u8()
                self.slots[5].data_width = ar.read_u8()
            opt_ver = ar.read_u16()
            ar.read_bytes(8 if opt_ver >= 4 else 7)
            tp["opt_ver"] = opt_ver
        elif t == PART_SLIDER:
            ar.read_bytes(2 + 48 + (8 if ver >= 0x21 else 0))
            if ver >= 0x88:
                v25 = ar.read_u16()
                f25 = ar.read_u16()
                if f25 & 1:
                    ar.read_bytes(17)
                if v25 >= 2:
                    ar.read_u8()
        elif t in (PART_ALARM_DISPLAY, PART_ALARM_BAR, PART_EVENT_DISPLAY):
            if t == PART_ALARM_BAR:
                ar.read_u8()
            ar.read_f64()
            has_al_ext = (ver >= 0xDC) if t == PART_ALARM_BAR else (ver >= 0x82)
            if has_al_ext:
                av = ar.read_u16()
                ar.read_u16()
                f0 = ar.read_u8()
                ar.read_bytes(8)
                if f0 & 1:
                    ar.read_std_wstring()
                    ar.read_byte_vec()
                afl = ar.read_u16()
                ar.read_u16()
                ar.read_u8()
                ar.read_std_wstring()
                ar.read_std_wstring()
                ar.read_u16()
                ar.read_std_wstring()
                ar.read_u8()
                ar.read_u32()
                if av >= 3 and (afl & 0x0008):
                    c8 = ar.read_u32()
                    ar.read_bytes(c8 * 2)
                if av >= 4 and (afl & 0x0010):
                    ar.read_bytes(12)
                if av >= 5 and (afl & 0x0020):
                    WtkPlcAddress.read_from(ar)
                if av >= 6:
                    b0 = ar.read_u8()
                    b1 = ar.read_u8()
                    if b0 & 1:
                        ar.read_bytes(5)
                    if b1 & 1:
                        ar.read_bytes(5)
                if av >= 7 and (afl & 0x0080):
                    WtkPlcAddress.read_from(ar)
                if av >= 8 and (afl & 0x0200):
                    WtkPlcAddress.read_from(ar)
                if av >= 10 and (afl & 0x0800):
                    ar.read_bytes(8)
                    for _ in range(8):
                        ar.read_u16()
                        ar.read_u8()
                        ar.read_std_wstring()
                        ar.read_std_wstring()
                if av >= 11 and ar.is_cmt_model and (afl & 0x1000):
                    WtkPlcAddress.read_from(ar)
                if av >= 12 and (afl & 0x0800):
                    c12 = ar.read_u32()
                    ar.read_bytes(c12 * 2)
                if av >= 13:
                    b692 = ar.read_u8()
                    if b692 & 1:
                        c13 = ar.read_u32()
                        ar.read_bytes(c13 * 2)
                if av >= 14:
                    b708 = ar.read_u8()
                    if b708 & 0x10:
                        ar.read_u16()
        elif t == PART_TREND_DISPLAY:
            tp["min_val"] = ar.read_f64()
            tp["max_val"] = ar.read_f64()
            ar.read_u32()
            ar.read_u32()
            if ver >= 0x34:
                ch_cnt = ar.read_u8()
                for _ in range(ch_cnt):
                    ar.read_u8()
                    ar.read_u8()
                    if ver >= 0x60:
                        ar.read_u8()
                    ar.read_bytes(32)
            else:
                ar.read_bytes((20 if ver >= 0x1B else 8) * 34)
            ar.read_bytes(3)
            self.slots[3].reg_type = ar.read_u8()
            self.slots[3].address_str = fr.cstring("slot3.address")
            self.slots[3].data_width = ar.read_u8()
            self.slots[3].addr_aux = ar.read_u8()
            self.slots[3].tag_type = ar.read_u32()
            self.slots[3].tag_name = fr.cstring("slot3.tag")
            if self.ext_flags[1] & 0x08:
                ar.read_cstring()
                ar.read_u8()
                ar.read_cstring()
                ar.read_cstring()
                ar.read_u32()
                ar.read_u8()
                ar.read_u8()
                ar.read_u8()
            if self.ext_flags[1] & 0x10:
                ar.read_cstring()
                ar.read_u8()
                ar.read_cstring()
                ar.read_cstring()
                ar.read_u32()
                ar.read_u8()
                ar.read_u8()
                ar.read_u8()
            if ver >= 0x7F:
                tv = ar.read_u16()
                tf = ar.read_u16()
                ar.read_u16()
                ar.read_std_wstring()
                ar.read_u8()
                ar.read_u32()
                if tf & 0x0001:
                    WtkPlcAddress.read_from(ar)
                if tf & 0x0004:
                    WtkPlcAddress.read_from(ar)
                if tv >= 2 and (tf & 0x0008):
                    ar.read_u8()
                if tv >= 6:
                    ar.read_u16()
                    sf6 = ar.read_u16()
                    if sf6 != 0:
                        raise CArchiveError(f"趋势图预留字段非零 0x{sf6:X} (偏移 0x{ar.pos - 2:X})")
                if tf & 0x0400:
                    WtkPlcAddress.read_from(ar)
                if tv >= 9 and (tf & 0x1000):
                    WtkPlcAddress.read_from(ar)
                if tv >= 10:
                    tf2 = ar.read_u16()
                    if tf2 & 0x0010:
                        ar.read_u16()
        elif t == 0x34:
            if ver >= 0x96:
                ar.read_u16()
                ar.read_u16()
                m34 = ar.read_u8()
                WtkPlcAddress.read_from(ar, has_extra_u16=(m34 & 1) != 0)
        elif t == 0x3E:
            ar.read_u16()
            ar.read_u8()
            ar.read_f64()
            ar.read_f64()
            ar.read_bytes(20)
            self.slots[3].device_name = fr.cstring("slot3.device_name")
            self.slots[3].reg_type = ar.read_u8()
            self.slots[3].address_str = fr.cstring("slot3.address")
            self.slots[3].tag_name = fr.cstring("slot3.tag")
            self.slots[3].tag_type = ar.read_u32()
            self.slots[3].index_reg = ar.read_u8()
            self.slots[3].user_flag = ar.read_u8()
            self.slots[3].data_width = ar.read_u8()
        elif t == PART_HISTORY_DATA:
            ar.read_bytes(4)
            if (not ar.is_cmt_model) and (self.ctrl_flags[0] & 2):
                for idx in (3, 4, 5):
                    self.slots[idx].device_name = fr.cstring(f"slot{idx}.device_name")
                    self.slots[idx].reg_type = ar.read_u8()
                    self.slots[idx].address_str = fr.cstring(f"slot{idx}.address")
                    self.slots[idx].data_width = ar.read_u8()
                    self.slots[idx].addr_aux = ar.read_u8()
                    self.slots[idx].tag_type = ar.read_u32()
                    self.slots[idx].tag_name = fr.cstring(f"slot{idx}.tag")
            ar.read_u32()
            if ver >= 0x85:
                hv = ar.read_u16()
                hf = ar.read_u16()
                if not ar.is_cmt_model:
                    if hf & 0x04:
                        WtkPlcAddress.read_from(ar)
                        WtkPlcAddress.read_from(ar)
                        WtkPlcAddress.read_from(ar)
                        ar.read_u32()
                    if hv >= 6 and (hf & 0x10):
                        WtkPlcAddress.read_from(ar)
                else:
                    ar.read_u8()
                    ar.read_u32()
                    ar.read_u8()
                    if hf & 0x05:
                        ar.read_u16()
                        ar.read_u8()
                        ar.read_u32()
                    if hf & 0x08:
                        WtkPlcAddress.read_from(ar)
                    if hv >= 5:
                        bcnt = ar.read_u32()
                        ar.read_bytes(bcnt)
                    if hv >= 6 and (hf & 0x10):
                        WtkPlcAddress.read_from(ar)
                    if hv >= 7 and (hf & 0x40):
                        WtkPlcAddress.read_from(ar)
                        WtkPlcAddress.read_from(ar)
                        WtkPlcAddress.read_from(ar)
                        ar.read_u32()
                    if hv >= 8 and (hf & 0x100):
                        WtkPlcAddress.read_from(ar)
                    if hv >= 9 and (hf & 0x800):
                        ar.read_u8()
        elif t == 0x23:
            ar.read_bytes(8)
        elif t == PART_RECIPE_VIEW:
            if ver >= 0xA5:
                v43 = ar.read_u16()
                f43 = ar.read_u16()
                if f43 & 1:
                    WtkPlcAddress.read_from(ar)
                if v43 >= 2:
                    ar.read_u8()
                    b1 = ar.read_u8()
                    if b1 != 0:
                        ar.read_u32()
                        ar.read_u8()
                if v43 >= 3:
                    c43 = ar.read_u32()
                    ar.read_bytes(c43 * 4)
        elif t in (0x27, 0x28, 0x2A, 0x2C, 0x2D, 0x33, 0x36, 0x37, 0x38, 0x3C, 0x3F, 0x50):
            pass  # 原实现走 switch 默认分支：无额外字节
        else:
            raise CArchiveError(
                f"未支持的控件类型 0x{t:02X} (偏移 0x{ar.pos - 1:X}, 描述={self.description!r})"
            )

        # CBaseObject::Serialize 公共段
        self.base = CBaseObjectData.read_from(fr, use_label_lib=self.use_label_lib)

        # 多语言样式覆盖尾段
        if 0x176 <= ver < 0x19D:
            if self._has_style_trailer():
                ar.read_bytes(self.base.state_count * 24 * 2)
        elif ver >= 0x19D:
            has_tr = ar.read_u8()
            if has_tr != 0:
                ar.read_u16()
                c1 = ar.read_u32()
                ar.read_bytes(c1 * 4)
                ar.read_u16()
                c2 = ar.read_u32()
                ar.read_bytes(c2 * 4)

    def _has_style_trailer(self) -> bool:
        t = self.part_type
        if t < 0x14 or t in (0x26, 0x2C, 0x30, 0x32, 0x40, 0x43):
            return False
        if t == 0x15:
            return self.use_label_lib != 0
        return True


# --------------------------------------------------------------------------
# 多态对象读取
# --------------------------------------------------------------------------

_OBJECT_CLASSES: dict[str, type[CObjectBase]] = {
    "CPointObject": CPointObject,
    "CCharDouble": CCharDouble,
    "CTrendLimit": CTrendLimit,
    "CDataBlock": CDataBlock,
    "CDrawObject": CDrawObject,
    "CPartObject": CPartObject,
}


def _read_pic_scale_vec(ar: Reader) -> None:
    cnt = ar.read_u32()
    for _ in range(cnt):
        ar.read_u16()
        ar.read_u8()
        ar.read_u16()
        kind = ar.read_u8()
        if kind == 0:
            ar.read_bytes(2)
        elif kind == 1:
            ar.read_bytes(4)


def _load_entry(ar: Reader, idx: int, where: int) -> tuple[str, int]:
    if not (0 <= idx < len(ar.load_array)):
        raise CArchiveError(f"CObject 类索引越界 {idx} (偏移 0x{where:X}, 表长 {len(ar.load_array)})")
    entry = ar.load_array[idx]
    if not isinstance(entry, tuple):
        raise CArchiveError(f"CObject 索引 {idx} 不是类登记项 (偏移 0x{where:X})")
    return entry[1], entry[2]


def read_object(fr: FieldReader, prefix: str) -> CObjectBase | None:
    ar = fr.ar
    start = ar.pos
    w = ar.read_u16()
    if w == 0x0000:
        return None
    if w == 0xFFFF:
        schema = ar.read_u16()
        name_len = ar.read_u16()
        name = ar.read_bytes(name_len).decode("ascii")
        ar.load_array.append(("class", name, schema))
    elif w == 0x7FFF:
        tag = ar.read_u32()
        if not (tag & 0x80000000):
            existing = ar.load_array[tag] if tag < len(ar.load_array) else None
            return existing if isinstance(existing, CObjectBase) else None
        name, schema = _load_entry(ar, tag & 0x7FFFFFFF, start)
    elif not (w & 0x8000):
        existing = ar.load_array[w] if w < len(ar.load_array) else None
        return existing if isinstance(existing, CObjectBase) else None
    else:
        name, schema = _load_entry(ar, w & 0x7FFF, start)

    cls = _OBJECT_CLASSES.get(name)
    if cls is None:
        raise UnknownObjectClass(f"未实现的 CObject 类 {name!r} (偏移 0x{start:X})")
    obj = cls()
    ar.load_array.append(obj)
    obj.read_from(fr.sub(prefix, obj.fields), prefix)
    obj.span = (start, ar.pos)
    return obj


def read_coblist(fr: FieldReader, prefix: str) -> list[CObjectBase]:
    ar = fr.ar
    cnt = ar.read_count()
    out: list[CObjectBase] = []
    for i in range(cnt):
        obj = read_object(fr, f"{prefix}[{i}].")
        if obj is not None:
            out.append(obj)
    return out

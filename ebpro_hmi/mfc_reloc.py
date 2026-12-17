"""MFC CArchive 类索引重定位（支持向窗口插入/克隆控件时同步平移后续全部 MFC 类标签）。

原理：
    EasyBuilder Pro 工程流使用 MFC CArchive::ReadObject / SerializeClass 序列化对象，
    读取时按顺序向全局 m_pLoadArray 追加条目（索引 1 起）：
        - 0xFFFF + schema + len + name : 首次注册类（占 1 个索引），ReadObject 紧接着登记对象（再占 1 个索引）
        - 0x8000 | idx                : 引用已注册类 idx

    向窗口插入 delta 个 CPartObject 后，插入点之后才首次注册（0xFFFF）的所有 MFC 类，
    其在 m_pLoadArray 中的索引全部后移 +delta。本模块精确解析插入点之后的各个 MFC 节，
    定位并重定位每一个受影响的类标签，零误伤、可逆、带严格数量与结构校验。
"""

from __future__ import annotations

import struct
from collections import Counter


class MfcRelocationError(ValueError):
    """无法安全完成 MFC 类索引重定位时抛出，拒绝写盘以保护工程完整性。"""


# 项目级单例类：仅以 0xFFFF 注册一次，后续不会再以 0x8000|idx 引用
KNOWN_SINGLETON_CLASSES = frozenset(
    {
        "CMailContactSettings",
        "CMailContactContainer",
        "CMailSettingsInfo",
        "CMailSMTPSettings",
        "CMailSenderInfo",
        "CEBRecipeContainerS",
    }
)

# 已完整适配结构化重定位的 MFC 类
KNOWN_HANDLED_CLASSES = frozenset(
    {
        "CCharDouble",
        "stABStructInfo",
        "CTagObject",
        "CDataLog",
        "CDataFormat",
        "CEventLog",
        "CEBEventLogMailSetting",
        "CEBEventLogMail",
        "CEBMailReceivers",
        "CEBMailAttachs",
        "CEBLabelString",
        "CMacroObject",
    }
)


def find_all_class_regs(stream: bytes, start: int = 0) -> list[tuple[int, int, str]]:
    """枚举 [start, EOF) 区间内全部 MFC CRuntimeClass (0xFFFF) 首次登记。"""
    regs: list[tuple[int, int, str]] = []
    pos = stream.find(b"\xff\xff", start)
    slen = len(stream)
    while pos >= 0:
        if pos + 6 < slen:
            sch, nlen = struct.unpack_from("<HH", stream, pos + 2)
            if sch <= 20 and 3 <= nlen <= 64 and pos + 6 + nlen <= slen:
                raw_name = stream[pos + 6 : pos + 6 + nlen]
                if (
                    raw_name[:1].isalpha()
                    and all(32 <= b < 127 for b in raw_name)
                    and all(chr(b).isalnum() or chr(b) == "_" for b in raw_name)
                ):
                    regs.append((pos, sch, raw_name.decode("ascii")))
        pos = stream.find(b"\xff\xff", pos + 1)
    return regs


def _read_cstra(buf: bytes, pos: int) -> tuple[str, int]:
    n = buf[pos]
    pos += 1
    if n == 0xFF:
        w = struct.unpack_from("<H", buf, pos)[0]
        pos += 2
        if w == 0xFFFE:
            n2 = buf[pos]
            pos += 1
            if n2 == 0xFF:
                n2 = struct.unpack_from("<H", buf, pos)[0]
                pos += 2
            return buf[pos : pos + n2 * 2].decode("utf-16-le", errors="ignore"), pos + n2 * 2
        n = w
    return buf[pos : pos + n].decode("latin1"), pos + n


def _skip_cstring(buf: bytes, pos: int) -> int:
    """跳过一个 MFC CString（支持 CStringW / CStringA 及长串前缀）。"""
    n = buf[pos]
    pos += 1
    if n < 0xFF:
        return pos + n
    w = struct.unpack_from("<H", buf, pos)[0]
    pos += 2
    if w == 0xFFFE:
        n2 = buf[pos]
        pos += 1
        if n2 < 0xFF:
            return pos + n2 * 2
        w2 = struct.unpack_from("<H", buf, pos)[0]
        pos += 2
        if w2 < 0xFFFF:
            return pos + w2 * 2
        dw = struct.unpack_from("<I", buf, pos)[0]
        pos += 4
        return pos + dw * 2
    if w < 0xFFFF:
        return pos + w
    dw = struct.unpack_from("<I", buf, pos)[0]
    pos += 4
    return pos + dw


def _skip_eventlog_mail_body(
    buf: bytes,
    pos: int,
    tag_recv: int,
    tag_att: int,
    tag_lbl: int,
    *,
    is_first_mail_of_first_ev: bool = False,
) -> tuple[int, list[tuple[int, int, str]]]:
    """结构化解析 CEBEventLogMail 体：CEBMailReceivers + CEBMailAttachs + 3 × CEBLabelString。"""
    hits: list[tuple[int, int, str]] = []

    # 1. CEBMailReceivers
    if is_first_mail_of_first_ev:
        if struct.unpack_from("<H", buf, pos)[0] != 0xFFFF:
            raise MfcRelocationError(f"期望首条 CEBMailReceivers 0xFFFF 注册于 0x{pos:X}")
        nlen = struct.unpack_from("<H", buf, pos + 4)[0]
        pos += 6 + nlen
    else:
        t = struct.unpack_from("<H", buf, pos)[0]
        if t != tag_recv:
            raise MfcRelocationError(
                f"期望 CEBMailReceivers 标签 0x{tag_recv:04X} 于 0x{pos:X}，实际 0x{t:04X}"
            )
        hits.append((pos, tag_recv, "CEBMailReceivers"))
        pos += 2
    for _ in range(3):
        cnt = struct.unpack_from("<I", buf, pos)[0]
        pos += 4
        for _ in range(cnt):
            pos = _skip_cstring(buf, pos)

    # 2. CEBMailAttachs
    if is_first_mail_of_first_ev:
        if struct.unpack_from("<H", buf, pos)[0] != 0xFFFF:
            raise MfcRelocationError(f"期望首条 CEBMailAttachs 0xFFFF 注册于 0x{pos:X}")
        nlen = struct.unpack_from("<H", buf, pos + 4)[0]
        pos += 6 + nlen
    else:
        t = struct.unpack_from("<H", buf, pos)[0]
        if t != tag_att:
            raise MfcRelocationError(
                f"期望 CEBMailAttachs 标签 0x{tag_att:04X} 于 0x{pos:X}，实际 0x{t:04X}"
            )
        hits.append((pos, tag_att, "CEBMailAttachs"))
        pos += 2
    att_cnt = struct.unpack_from("<I", buf, pos)[0]
    pos += 4
    for _ in range(att_cnt):
        pos = _skip_cstring(buf, pos)
    pos += 8  # 两个固定 u32

    # 3. 3 × CEBLabelString
    for k in range(3):
        if is_first_mail_of_first_ev and k == 0:
            if struct.unpack_from("<H", buf, pos)[0] != 0xFFFF:
                raise MfcRelocationError(f"期望首条 CEBLabelString 0xFFFF 注册于 0x{pos:X}")
            nlen = struct.unpack_from("<H", buf, pos + 4)[0]
            pos += 6 + nlen
        else:
            t = struct.unpack_from("<H", buf, pos)[0]
            if t != tag_lbl:
                raise MfcRelocationError(
                    f"期望 CEBLabelString 标签 0x{tag_lbl:04X} 于 0x{pos:X}，实际 0x{t:04X}"
                )
            hits.append((pos, tag_lbl, "CEBLabelString"))
            pos += 2
        pos += 5  # u32 + u8
        pos = _skip_cstring(buf, pos)

    return pos, hits


def collect_mfc_tag_relocations(stream: bytes, insert_offset: int) -> list[tuple[int, int, str]]:
    """收集 insert_offset 之后所有需要随插入对象同步平移的 MFC 类标签 (offset, old_tag, class_name)。"""
    regs = find_all_class_regs(stream, insert_offset)
    if not regs:
        return []

    # 安全闸门：遇到未适配的 MFC 类（例如系统窗口前的 CDrawObject 或未知类）立即报错中止
    unknown = [
        f"{name}@0x{off:X}"
        for off, _sch, name in regs
        if name not in KNOWN_SINGLETON_CLASSES and name not in KNOWN_HANDLED_CLASSES
    ]
    if unknown:
        raise MfcRelocationError(
            f"插入点 0x{insert_offset:X} 之后存在未适配的 MFC 类首次注册 ({unknown[:5]})，"
            f"为保护工程完整性拒绝插入；请选用常规用户窗口（如索引 >= 4 的画面）。"
        )

    reg_map: dict[str, tuple[int, int]] = {}
    reg_order: list[str] = []
    for off, sch, name in regs:
        if name not in reg_map:
            reg_map[name] = (off, sch)
            reg_order.append(name)

    def next_reg_after(name: str) -> int:
        idx = reg_order.index(name)
        return reg_map[reg_order[idx + 1]][0] if idx + 1 < len(reg_order) else len(stream)

    results: list[tuple[int, int, str]] = []

    # 1. CCharDouble（选项列表/下拉框内嵌字符串数值对象）
    if "CCharDouble" in reg_map:
        reg_off, _ = reg_map["CCharDouble"]
        p = reg_off + 6 + len("CCharDouble")
        l0 = struct.unpack_from("<I", stream, p)[0]
        p += 4 + l0
        cnt0 = struct.unpack_from("<H", stream, reg_off - 2)[0]
        if cnt0 >= 2:
            tag_cd = struct.unpack_from("<H", stream, p)[0]
            if not (0x8001 <= tag_cd <= 0xFFFE):
                raise MfcRelocationError(f"CCharDouble 类标签异常: 0x{tag_cd:04X} @ 0x{p:X}")
            end_bound = next_reg_after("CCharDouble")
            pat = struct.pack("<H", tag_cd)
            cur = stream.find(pat, reg_off + 6, end_bound)
            while cur >= 0:
                if cur + 6 <= end_bound:
                    sl = struct.unpack_from("<I", stream, cur + 2)[0]
                    if 1 <= sl <= 64 and cur + 6 + sl <= end_bound:
                        raw_s = stream[cur + 6 : cur + 6 + sl]
                        if all(32 <= b < 127 for b in raw_s):
                            results.append((cur, tag_cd, "CCharDouble"))
                            cur = stream.find(pat, cur + 6 + sl, end_bound)
                            continue
                cur = stream.find(pat, cur + 1, end_bound)

    # 2. stABStructInfo（PLC 结构体表）
    if "stABStructInfo" in reg_map:
        reg_off, _ = reg_map["stABStructInfo"]
        end_bound = next_reg_after("stABStructInfo")
        p = reg_off + 6 + len("stABStructInfo")
        _, p = _read_cstra(stream, p)
        p += 1  # flag
        mcnt = struct.unpack_from("<I", stream, p)[0]
        p += 4
        for _ in range(mcnt):
            _, p = _read_cstra(stream, p)
            _, p = _read_cstra(stream, p)
            p += 21
        if p + 2 <= end_bound:
            tag_ab = struct.unpack_from("<H", stream, p)[0]
            if 0x8001 <= tag_ab <= 0xFFFE:
                pat = struct.pack("<H", tag_ab)
                cur = stream.find(pat, p, end_bound)
                while cur >= 0:
                    if cur + 3 < end_bound:
                        nl = stream[cur + 2]
                        if 1 <= nl <= 254 and cur + 3 + nl <= end_bound:
                            nm = stream[cur + 3 : cur + 3 + nl]
                            try:
                                decoded = nm.decode("utf-8")
                                if decoded and all(ch.isprintable() for ch in decoded):
                                    results.append((cur, tag_ab, "stABStructInfo"))
                                    cur = stream.find(pat, cur + 3 + nl, end_bound)
                                    continue
                            except UnicodeDecodeError:
                                pass
                    cur = stream.find(pat, cur + 1, end_bound)

    # 3. CTagObject（全局标签表）
    if "CTagObject" in reg_map:
        reg_off, _ = reg_map["CTagObject"]
        end_bound = next_reg_after("CTagObject")
        cnt = struct.unpack_from("<H", stream, reg_off - 2)[0]
        if cnt == 0xFFFF:
            cnt = struct.unpack_from("<I", stream, reg_off - 4)[0]
        if cnt >= 2:
            cand_counts: dict[int, list[int]] = {}
            for pos in range(reg_off + 16, end_bound - 4):
                if stream[pos + 2 : pos + 4] == b"\x00\x00" and (
                    stream[pos + 4 : pos + 7] == b"\xff\xfe\xff" or stream[pos + 4] == 0
                ):
                    t = struct.unpack_from("<H", stream, pos)[0]
                    if 0x8001 <= t <= 0xFFFE:
                        cand_counts.setdefault(t, []).append(pos)
            matches = [(t, offs) for t, offs in cand_counts.items() if len(offs) == cnt - 1]
            if len(matches) != 1:
                raise MfcRelocationError(
                    f"CTagObject 类标签无法唯一确定: count={cnt}, matches={[(hex(t), len(o)) for t, o in matches]}"
                )
            tag_obj, offs = matches[0]
            for o in offs:
                results.append((o, tag_obj, "CTagObject"))

    # 4. CDataLog & CDataFormat（资料取样表，可选）
    if "CDataLog" in reg_map:
        reg_off, _ = reg_map["CDataLog"]
        end_bound = reg_map["CEventLog"][0] if "CEventLog" in reg_map else next_reg_after("CDataLog")
        cnt_dl = struct.unpack_from("<H", stream, reg_off - 2)[0]
        tag_dl: int | None = None
        if cnt_dl >= 2:
            cand_counts = {}
            for pos in range(reg_off + 14, end_bound - 4):
                if stream[pos + 2] == 0 and (
                    stream[pos + 3 : pos + 6] == b"\xff\xfe\xff" or stream[pos + 3] == 0
                ):
                    t = struct.unpack_from("<H", stream, pos)[0]
                    if 0x8001 <= t <= 0xFFFE:
                        cand_counts.setdefault(t, []).append(pos)
            matches = [(t, offs) for t, offs in cand_counts.items() if len(offs) == cnt_dl - 1]
            if "CDataFormat" in reg_map:
                df_reg = reg_map["CDataFormat"][0]
                refined = [(t, offs) for t, offs in matches if offs[0] > df_reg]
                if len(refined) == 1:
                    matches = refined
            if len(matches) != 1:
                raise MfcRelocationError(
                    f"CDataLog 类标签无法唯一确定: count={cnt_dl}, matches={[(hex(t), len(o)) for t, o in matches]}"
                )
            tag_dl, offs = matches[0]
            for o in offs:
                results.append((o, tag_dl, "CDataLog"))
        if "CDataFormat" in reg_map:
            df_reg = reg_map["CDataFormat"][0]
            tag_df: int | None = (tag_dl + 2) if tag_dl is not None else None
            if tag_df is None:
                # 仅有 1 条 CDataLog 时，检查 CDataFormat 之后是否存在重复标签
                cnt_df = struct.unpack_from("<H", stream, df_reg - 2)[0]
                if cnt_df >= 2:
                    raise MfcRelocationError("单条 CDataLog 且多条 CDataFormat 场景暂未适配")
            if tag_df is not None:
                pat = struct.pack("<H", tag_df)
                cur = stream.find(pat, df_reg + 17, end_bound)
                while cur >= 0:
                    if cur + 6 <= end_bound and (
                        stream[cur + 3 : cur + 6] == b"\xff\xfe\xff" or stream[cur + 3] == 0
                    ):
                        results.append((cur, tag_df, "CDataFormat"))
                    cur = stream.find(pat, cur + 2, end_bound)

    # 5. CEventLog 及其 5 个嵌套 SerializeClass 子类
    tag_lbl: int | None = None
    cnt_ev: int = 0
    if "CEventLog" in reg_map:
        ev_reg, _ = reg_map["CEventLog"]
        end_bound = reg_map["CMacroObject"][0] if "CMacroObject" in reg_map else len(stream)
        cnt_ev = struct.unpack_from("<H", stream, ev_reg - 2)[0]
        if cnt_ev == 0xFFFF:
            cnt_ev = struct.unpack_from("<I", stream, ev_reg - 4)[0]

        lbl_reg = reg_map["CEBLabelString"][0]
        p = lbl_reg + 6 + len("CEBLabelString") + 5
        p = _skip_cstring(stream, p)
        tag_lbl = struct.unpack_from("<H", stream, p)[0]
        if not (0x8007 <= tag_lbl <= 0xFFFE):
            raise MfcRelocationError(f"CEBLabelString 类标签异常: 0x{tag_lbl:04X} @ 0x{p:X}")
        tag_ev = tag_lbl - 6
        tag_ms = tag_lbl - 4
        tag_mail = tag_lbl - 3
        tag_recv = tag_lbl - 2
        tag_att = tag_lbl - 1

        # 第 0 条 EventLog 的邮件尾段（紧跟 CEBEventLogMail 首次注册之后）
        mail0_reg = reg_map["CEBEventLogMail"][0]
        p0 = mail0_reg + 6 + len("CEBEventLogMail")
        p0, h0a = _skip_eventlog_mail_body(
            stream, p0, tag_recv, tag_att, tag_lbl, is_first_mail_of_first_ev=True
        )
        results.extend(h0a)
        if struct.unpack_from("<H", stream, p0)[0] != tag_mail:
            raise MfcRelocationError(f"EventLog #0 第 2 封邮件标签异常于 0x{p0:X}")
        results.append((p0, tag_mail, "CEBEventLogMail"))
        p0, h0b = _skip_eventlog_mail_body(
            stream, p0 + 2, tag_recv, tag_att, tag_lbl, is_first_mail_of_first_ev=False
        )
        results.extend(h0b)

        # 第 1 .. cnt_ev-1 条 EventLog 逐条结构化遍历
        sig6 = struct.pack("<HHH", tag_ms, tag_mail, tag_recv)
        cur = p0
        for ev_i in range(1, cnt_ev):
            t = struct.unpack_from("<H", stream, cur)[0]
            if t != tag_ev:
                raise MfcRelocationError(
                    f"EventLog #{ev_i}: 期望标签 0x{tag_ev:04X} 于 0x{cur:X}，实际 0x{t:04X}"
                )
            results.append((cur, tag_ev, "CEventLog"))
            ms_pos = stream.find(sig6, cur + 2, end_bound)
            if ms_pos < 0:
                raise MfcRelocationError(f"EventLog #{ev_i}: 在 0x{cur:X} 之后找不到 MailSetting 签名")
            results.append((ms_pos, tag_ms, "CEBEventLogMailSetting"))
            results.append((ms_pos + 2, tag_mail, "CEBEventLogMail"))
            p_next, ha = _skip_eventlog_mail_body(stream, ms_pos + 4, tag_recv, tag_att, tag_lbl)
            results.extend(ha)
            t2 = struct.unpack_from("<H", stream, p_next)[0]
            if t2 != tag_mail:
                raise MfcRelocationError(
                    f"EventLog #{ev_i} mail2: 期望 0x{tag_mail:04X} 于 0x{p_next:X}，实际 0x{t2:04X}"
                )
            results.append((p_next, tag_mail, "CEBEventLogMail"))
            p_next, hb = _skip_eventlog_mail_body(stream, p_next + 2, tag_recv, tag_att, tag_lbl)
            results.extend(hb)
            cur = p_next

    # 6. CMacroObject（宏指令表）
    if "CMacroObject" in reg_map:
        m_reg, _ = reg_map["CMacroObject"]
        cnt_m = struct.unpack_from("<H", stream, m_reg - 2)[0]
        if cnt_m == 0xFFFF:
            cnt_m = struct.unpack_from("<I", stream, m_reg - 4)[0]
        if cnt_m >= 2:
            if tag_lbl is None:
                raise MfcRelocationError("缺少 CEventLog 基准，无法安全推导 CMacroObject 类标签")
            tag_macro = tag_lbl + cnt_ev
            pat = struct.pack("<H", tag_macro)
            found_m: list[int] = []
            mc = stream.find(pat, m_reg + 18)
            while mc >= 0:
                found_m.append(mc)
                mc = stream.find(pat, mc + 2)
            if len(found_m) != cnt_m - 1:
                raise MfcRelocationError(
                    f"CMacroObject 数量校验失败: 期望 {cnt_m - 1}，实际 {len(found_m)} (tag=0x{tag_macro:04X})"
                )
            for o in found_m:
                results.append((o, tag_macro, "CMacroObject"))

    # 校验无重复偏移
    seen: set[int] = set()
    for off, _tag, _cls in results:
        if off in seen:
            raise MfcRelocationError(f"MFC 重定位偏移重复: 0x{off:X}")
        seen.add(off)

    results.sort(key=lambda x: x[0])
    return results


def build_relocation_patches(
    stream: bytes,
    insert_offset: int,
    delta: int,
) -> tuple[list[tuple[int, int, bytes]], dict[str, int]]:
    """生成将 insert_offset 之后所有受影响 MFC 类标签平移 +delta 的字节补丁列表与分类型统计。"""
    if delta == 0:
        return [], {}
    relocs = collect_mfc_tag_relocations(stream, insert_offset)
    patches: list[tuple[int, int, bytes]] = []
    counts: Counter[str] = Counter()
    for off, old_tag, cls_name in relocs:
        new_tag = old_tag + delta
        if not (0x8001 <= new_tag <= 0xFFFE):
            raise MfcRelocationError(
                f"MFC 类标签 {cls_name} (0x{old_tag:04X}) 平移 {delta:+d} 越出 15 位范围"
            )
        patches.append((off, off + 2, struct.pack("<H", new_tag)))
        counts[cls_name] += 1
    return patches, dict(counts)

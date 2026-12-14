"""IO 表与 PLC 变量表加载器（支持 .xlsx / .csv / .json，零第三方依赖）+ 西门子地址互转。"""

from __future__ import annotations

import csv
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any


# --------------------------------------------------------------------------
# 西门子 S7-1200/1500 绝对地址 <-> 威纶通 EBPro 寄存器区码 / 地址串 互转
# --------------------------------------------------------------------------

SIEMENS_AREA_TO_REG: dict[str, int] = {
    "I": 1,
    "Q": 2,
    "M": 3,
    "DBnBit": 111,
    "DBn": 100,
    "IW": 12,
    "QW": 13,
    "MW": 14,
    "ID": 15,
    "QD": 16,
    "MD": 17,
}

REG_TO_SIEMENS_AREA: dict[int, str] = {v: k for k, v in SIEMENS_AREA_TO_REG.items()}

_BIT_ADDR_RE = re.compile(r"^%?([IQM])(\d+)\.([0-7])$", re.IGNORECASE)
_DB_BIT_RE = re.compile(r"^DB(\d+)\.DBX(\d+)\.([0-7])$", re.IGNORECASE)
_WORD_ADDR_RE = re.compile(r"^%?([IQM])([BWD])(\d+)$", re.IGNORECASE)
_DB_WORD_RE = re.compile(r"^DB(\d+)\.DB([BWD])(\d+)$", re.IGNORECASE)


def siemens_to_eb(addr: str) -> dict[str, Any] | None:
    """将西门子绝对地址（如 I50.6、Q24.2、M12.3、DB200.DBX102.3）转为威纶通 reg_type + address。"""
    s = addr.strip()
    m = _BIT_ADDR_RE.match(s)
    if m:
        area = m.group(1).upper()
        byte_no, bit_no = int(m.group(2)), int(m.group(3))
        return {
            "siemens": f"{area}{byte_no}.{bit_no}",
            "area": area,
            "reg_type": SIEMENS_AREA_TO_REG[area],
            "address": f"{byte_no * 10 + bit_no}",
            "data_type": "BOOL",
        }
    m = _DB_BIT_RE.match(s)
    if m:
        db_no, byte_no, bit_no = int(m.group(1)), int(m.group(2)), int(m.group(3))
        # 威纶通 DBnBit 编码：DB号 * 100000 + 字节号 * 10 + 位号（字节号占 4 位十进制）
        eb_val = f"{db_no}{byte_no:04d}{bit_no}"
        return {
            "siemens": f"DB{db_no}.DBX{byte_no}.{bit_no}",
            "area": "DBnBit",
            "reg_type": 111,
            "address": eb_val,
            "data_type": "BOOL",
        }
    m = _WORD_ADDR_RE.match(s)
    if m:
        area = m.group(1).upper() + m.group(2).upper()
        if area in SIEMENS_AREA_TO_REG:
            return {
                "siemens": f"{area}{int(m.group(3))}",
                "area": area,
                "reg_type": SIEMENS_AREA_TO_REG[area],
                "address": str(int(m.group(3))),
                "data_type": "WORD" if m.group(2).upper() == "W" else "DWORD",
            }
    m = _DB_WORD_RE.match(s)
    if m:
        db_no, width, byte_no = int(m.group(1)), m.group(2).upper(), int(m.group(3))
        eb_val = f"{db_no}{byte_no:04d}"
        return {
            "siemens": f"DB{db_no}.DB{width}{byte_no}",
            "area": "DBn",
            "reg_type": 100,
            "address": eb_val,
            "data_type": {"B": "BYTE", "W": "WORD", "D": "DWORD"}[width],
        }
    return None


def eb_to_siemens(reg_type: int, address: str) -> str | None:
    """将威纶通 reg_type + address 反向格式化为人类/AI 易读的西门子地址。"""
    if not address or not address.isdigit():
        return None
    n = int(address)
    if reg_type in (1, 2, 3):
        area = REG_TO_SIEMENS_AREA[reg_type]
        return f"{area}{n // 10}.{n % 10}"
    if reg_type == 111 and len(address) >= 6:
        bit = int(address[-1])
        byte_no = int(address[-5:-1])
        db_no = int(address[:-5])
        return f"DB{db_no}.DBX{byte_no}.{bit}"
    if reg_type == 100 and len(address) >= 5:
        byte_no = int(address[-4:])
        db_no = int(address[:-4])
        return f"DB{db_no}.DBW{byte_no}"
    area = REG_TO_SIEMENS_AREA.get(reg_type)
    return f"{area}:{address}" if area else None


# --------------------------------------------------------------------------
# 零依赖 Excel (.xlsx) 读取
# --------------------------------------------------------------------------

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _col_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def read_xlsx_sheets(path: str) -> dict[str, list[list[str]]]:
    """纯标准库读取 .xlsx 所有工作表，返回 {sheet_name: [[cell_str, ...], ...]}。"""
    sheets: dict[str, list[list[str]]] = {}
    with zipfile.ZipFile(path, "r") as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", _NS):
                texts = [t.text or "" for t in si.findall(".//m:t", _NS)]
                shared.append("".join(texts))

        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rid_to_target = {
            rel.attrib["Id"]: rel.attrib["Target"].lstrip("/")
            for rel in rels_root
            if "Id" in rel.attrib and "Target" in rel.attrib
        }

        for sh in wb_root.findall(".//m:sheet", _NS):
            name = sh.attrib.get("name", "")
            rid = sh.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id", "")
            target = rid_to_target.get(rid, "")
            if not target.startswith("xl/"):
                target = "xl/" + target
            if target not in zf.namelist():
                continue
            ws_root = ET.fromstring(zf.read(target))
            rows_out: list[list[str]] = []
            for row in ws_root.findall(".//m:sheetData/m:row", _NS):
                cells: dict[int, str] = {}
                max_c = -1
                for c in row.findall("m:c", _NS):
                    ci = _col_index(c.attrib.get("r", "A1"))
                    ctype = c.attrib.get("t", "")
                    val = ""
                    if ctype == "s":
                        v = c.find("m:v", _NS)
                        if v is not None and v.text and v.text.isdigit():
                            si_idx = int(v.text)
                            if 0 <= si_idx < len(shared):
                                val = shared[si_idx]
                    elif ctype == "inlineStr":
                        val = "".join(t.text or "" for t in c.findall(".//m:t", _NS))
                    else:
                        v = c.find("m:v", _NS)
                        if v is not None and v.text is not None:
                            val = v.text
                    cells[ci] = val.strip()
                    if ci > max_c:
                        max_c = ci
                if max_c >= 0:
                    line = [cells.get(i, "") for i in range(max_c + 1)]
                    if any(line):
                        rows_out.append(line)
            sheets[name] = rows_out
    return sheets


# --------------------------------------------------------------------------
# 统一 IO 表 & 变量表解析（自动识别并排 DI/DQ IO 表、电机表、CSV、TIA JSON）
# --------------------------------------------------------------------------

_IO_CELL_RE = re.compile(r"^%?(?:[IQM]\d+\.[0-7]|[IQM][BWD]\d+|DB\d+\.DB[XBWD]\d+(?:\.[0-7])?)$", re.IGNORECASE)
_EQUIP_RE = re.compile(r"^[A-Z]{1,4}\d+[A-Z0-9\-]*$")


def load_io_table(path: str) -> dict[str, Any]:
    """加载 .xlsx / .csv / .json IO 表或变量表，返回标准化条目列表与电机映射。"""
    p = Path(path)
    ext = p.suffix.lower()
    entries: list[dict[str, Any]] = []
    equipment_map: dict[str, dict[str, str]] = {}
    sheets_summary: dict[str, int] = {}

    if ext == ".xlsx":
        sheets = read_xlsx_sheets(path)
        for sname, rows in sheets.items():
            count_before = len(entries)
            current_group = ""
            # 电机/设备表识别（表头含 编号 & 名称）
            header = rows[0] if rows else []
            is_motor_sheet = any("编号" in h for h in header) and any("名称" in h for h in header)
            if is_motor_sheet:
                code_col = next((i for i, h in enumerate(header) if "编号" in h), 1)
                name_col = next((i for i, h in enumerate(header) if "名称" in h), 2)
                for row_idx, r in enumerate(rows[1:], start=2):
                    if r and r[0]:
                        current_group = r[0]
                    code = r[code_col].strip() if code_col < len(r) else ""
                    name = r[name_col].strip() if name_col < len(r) else ""
                    if code and name:
                        equipment_map[code.upper()] = {"code": code, "name": name, "group": current_group, "sheet": sname, "row": str(row_idx)}
                        entries.append({
                            "kind": "equipment",
                            "sheet": sname,
                            "row": row_idx,
                            "group": current_group,
                            "equipment": code,
                            "name": name,
                            "address": "",
                            "eb": None,
                        })
                sheets_summary[sname] = len(entries) - count_before
                continue

            # 通用 IO 表扫描（自动支持左右并排 DI/DQ 多列布局！）
            for row_idx, r in enumerate(rows, start=1):
                if r and r[0] and not _IO_CELL_RE.match(r[0]):
                    current_group = r[0]
                for ci, cell in enumerate(r):
                    if _IO_CELL_RE.match(cell):
                        desc = r[ci + 1].strip() if ci + 1 < len(r) else ""
                        equip = r[ci + 2].strip() if ci + 2 < len(r) else ""
                        if equip and _IO_CELL_RE.match(equip):
                            equip = ""
                        if not desc or desc in ("备用", "备用DI", "备用DQ", "预留"):
                            continue
                        eb = siemens_to_eb(cell)
                        entries.append({
                            "kind": "io",
                            "sheet": sname,
                            "row": row_idx,
                            "group": current_group,
                            "address": eb["siemens"] if eb else cell,
                            "name": desc,
                            "equipment": equip,
                            "eb": eb,
                        })
            sheets_summary[sname] = len(entries) - count_before

    elif ext == ".csv":
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            for row_idx, row in enumerate(csv.DictReader(f), start=2):
                addr = (row.get("address") or row.get("地址") or row.get("LogicalAddress") or "").strip()
                name = (row.get("name") or row.get("名称") or row.get("comment") or row.get("描述") or "").strip()
                tag = (row.get("tag") or row.get("symbol") or row.get("标签") or "").strip()
                if not (addr or name or tag):
                    continue
                entries.append({
                    "kind": "csv",
                    "row": row_idx,
                    "address": addr,
                    "name": name,
                    "tag": tag,
                    "equipment": (row.get("equipment") or row.get("设备") or "").strip(),
                    "eb": siemens_to_eb(addr) if addr else None,
                })
        sheets_summary["csv"] = len(entries)

    elif ext == ".json":
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        tags = data if isinstance(data, list) else data.get("tags") or []
        for idx, t in enumerate(tags):
            if not isinstance(t, dict):
                continue
            addr = str(t.get("address") or t.get("logicalAddress") or "").strip()
            eb = t.get("ebAddress") or (siemens_to_eb(addr) if addr else None)
            entries.append({
                "kind": "json",
                "index": idx,
                "name": str(t.get("name") or ""),
                "symbol": str(t.get("symbol") or t.get("tag") or ""),
                "comment": str(t.get("comment") or ""),
                "equipment": str(t.get("equipment") or ""),
                "data_type": str(t.get("dataType") or t.get("data_type") or ""),
                "address": addr,
                "eb": eb,
            })
        sheets_summary["json"] = len(entries)
    else:
        raise ValueError(f"不支持的文件格式: {ext}（支持 .xlsx / .csv / .json）")

    return {
        "file": str(p),
        "total": len(entries),
        "sheets": sheets_summary,
        "equipment_count": len(equipment_map),
        "equipment_map": equipment_map,
        "entries": entries,
    }


def search_io_entries(
    table: dict[str, Any],
    query: str,
    *,
    sheet: str | None = None,
    area: str | None = None,
    limit: int = 40,
) -> list[dict[str, Any]]:
    """按空格分隔的多关键词（AND 关系）在 IO/变量表中检索，并按相关性排序。"""
    tokens = [tok.strip().lower() for tok in re.split(r"[\s,，/]+", query) if tok.strip()]
    area_u = area.upper() if area else None
    results: list[tuple[int, dict[str, Any]]] = []

    for e in table["entries"]:
        if sheet and sheet not in str(e.get("sheet", "")):
            continue
        if area_u:
            e_area = (e.get("eb") or {}).get("area", "").upper()
            if e_area != area_u:
                continue
        hay = " ".join(
            str(e.get(k, "")) for k in ("name", "comment", "symbol", "tag", "equipment", "address", "group")
        ).lower()
        if tokens and not all(tok in hay for tok in tokens):
            continue
        # 简单打分：精确命中设备号或名称更靠前
        score = 0
        for tok in tokens:
            if tok == str(e.get("equipment", "")).lower():
                score += 5
            if tok in str(e.get("name", "")).lower():
                score += 3
            if tok in str(e.get("address", "")).lower() or tok in str(e.get("symbol", "")).lower():
                score += 2
        results.append((score, e))

    results.sort(key=lambda x: -x[0])
    return [r[1] for r in results[:limit]]

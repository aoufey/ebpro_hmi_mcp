"""端到端自检脚本：验证 hmi_clone_widgets 克隆指示灯(0x17)/文本框(0x15)/数值显示框(0x1E)及 MFC 重定位。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import mcp_server  # noqa: E402
from ebpro_hmi import anchor, container, mfc_reloc  # noqa: E402

CMTP_511 = os.environ.get("EBPRO_TEST_CMTP") or (sys.argv[1] if len(sys.argv) > 1 else "")
CMTP_514 = os.environ.get("EBPRO_TEST_CMTP_BASE") or (sys.argv[2] if len(sys.argv) > 2 else "")
CMTP_514_BAK1 = os.environ.get("EBPRO_TEST_CMTP_PLUS1") or (sys.argv[3] if len(sys.argv) > 3 else "")
TEST_WINDOW = os.environ.get("EBPRO_TEST_WINDOW") or (sys.argv[4] if len(sys.argv) > 4 else "自动线-IO监控")


def test_ebpro_ground_truth_tail() -> None:
    """用真实 EBPro 保存的 514 vs 514.bak1（相差 1 个位指示灯）做 4.4MB 尾段逐字节比对。"""
    with open(CMTP_514, "rb") as f:
        s1, _ = container.unpack(f.read())
    with open(CMTP_514_BAK1, "rb") as f:
        s2, _ = container.unpack(f.read())

    w1 = anchor.find_windows(s1)
    w2 = anchor.find_windows(s2)
    io_idx = next(i for i, (_, t) in enumerate(w1) if t == "自动线-IO监控")
    nxt_o1 = w1[io_idx + 1][0]
    nxt_o2 = w2[io_idx + 1][0]

    mcp_server.tool_open({"file": CMTP_514})
    layout = mcp_server.tool_inspect_window(
        {"file": CMTP_514, "window": "自动线-IO监控", "include_colors": False}
    )
    lamp0 = next(c for c in layout["controls"] if c["part_type"] == "0x17")

    res = mcp_server.tool_clone_widgets({
        "file": CMTP_514,
        "items": [{"source_offset": lamp0["offset"]}],
    })
    assert res["cloned_count"] == 1
    assert res["relocated_mfc_tags"] == 8546

    doc = mcp_server._doc(CMTP_514)
    w_new = doc.list_windows()
    nxt_new = w_new[io_idx + 1][0]
    assert doc.stream[nxt_new:] == s2[nxt_o2:], "尾段 4.4MB 未能与真实 EBPro 保存逐字节一致!"
    print(f"[1] EBPro ground-truth 4.4MB tail byte-for-byte match PASSED (8546 MFC tags relocated)")


def test_clone_three_types_and_save() -> None:
    """在 511 工程中克隆指示灯(0x17)、文本框(0x15)、数值显示框(0x1E)（含跨窗口克隆+二次克隆+排版+写盘回读）。"""
    mcp_server.tool_open({"file": CMTP_511})

    # 找一个含指示灯与文本框的窗口，以及一个含数值显示框(0x1E)的窗口
    io_layout = mcp_server.tool_inspect_window(
        {"file": CMTP_511, "window": "自动线-IO监控", "include_colors": False}
    )
    lamp_src = next(c for c in io_layout["controls"] if c["part_type"] == "0x17")
    text_src = io_layout["texts"][0]

    # 查找含 0x1E 数值显示框的窗口
    num_src = None
    num_win = ""
    for winfo in mcp_server.tool_list_windows({"file": CMTP_511})["windows"]:
        lay = mcp_server.tool_inspect_window(
            {"file": CMTP_511, "window": winfo["title"], "part_types": ["0x1E"], "include_colors": False, "include_texts": False}
        )
        if lay["controls"]:
            num_src = lay["controls"][0]
            num_win = winfo["title"]
            break
    assert num_src is not None, "未找到 0x1E 数值显示框模板"
    print(f"    Templates: Text={text_src['offset']}, BitLamp={lamp_src['offset']}, NumDisp={num_src['offset']} (from {num_win!r})")

    # 一次克隆 3 类控件到 自动线-IO监控，并同步改文字、坐标、西门子地址与标签
    res1 = mcp_server.tool_clone_widgets({
        "file": CMTP_511,
        "target_window": "自动线-IO监控",
        "items": [
            {
                "source_offset": text_src["offset"],
                "left": 60,
                "top": 680,
                "text": "克隆文本框测试",
                "new_description": "CLONE_TEXT_1",
            },
            {
                "source_offset": lamp_src["offset"],
                "left": 220,
                "top": 680,
                "siemens_address": "I55.3",
                "new_description": "CLONE_LAMP_1",
            },
            {
                "source_offset": num_src["offset"],
                "left": 280,
                "top": 680,
                "tag": "PLC.Blocks.DB_HMI_IO_Window.TestValue",
                "limits": [0, 999, 0, 999],
                "new_description": "CLONE_NUM_1",
            },
        ],
    })
    assert res1["cloned_count"] == 3
    assert res1["target_obj_count_after"] == res1["target_obj_count_before"] + 3
    new_offs = [c["new_offset"] for c in res1["cloned"]]
    print(f"[2] Cloned 3 types (Text/BitLamp/NumDisp) OK: new_offsets={new_offs}, relocated={res1['relocated_mfc_tags']}")

    # 对刚克隆出的 3 个控件直接做垂直居中对齐
    arr = mcp_server.tool_arrange({
        "file": CMTP_511,
        "mode": "align",
        "align": "top",
        "target": 700,
        "offsets": new_offs,
    })
    assert arr["moved_widgets"] == 3

    # 再执行第二次克隆（验证连续多次 MFC 重定位与 count=2）
    res2 = mcp_server.tool_clone_widgets({
        "file": CMTP_511,
        "target_window": "自动线-IO监控",
        "items": [
            {
                "source_offset": new_offs[1],
                "count": 2,
                "dy": 40,
                "siemens_address": "Q62.1",
            }
        ],
    })
    assert res2["cloned_count"] == 2
    print(f"[3] Second chained clone (count=2) OK: total obj_count={res2['target_obj_count_after']}")

    # 保存到临时文件并完全独立重新打开验证
    with tempfile.TemporaryDirectory() as td:
        out_path = str(Path(td) / "test_cloned_511.cmtp")
        saved = mcp_server.tool_save({"file": CMTP_511, "out_path": out_path})
        assert saved["bytes"] > 0

        # 独立解包校验
        with open(out_path, "rb") as f:
            raw = f.read()
        stream, info = container.unpack(raw)
        assert container.pack(stream, info) == raw

        # 独立重新打开检查 3 个新控件与 MFC 尾段
        mcp_server.tool_open({"file": out_path})
        re_layout = mcp_server.tool_inspect_window(
            {"file": out_path, "window": "自动线-IO监控", "include_colors": False}
        )
        t_hits = [t for t in re_layout["texts"] if t["text"] == "克隆文本框测试"]
        l_hits = [
            c for c in re_layout["controls"]
            if c["description"] == "CLONE_LAMP_1" and c["slots"][0].get("siemens") == "I55.3"
        ]
        n_hits = [c for c in re_layout["controls"] if c["description"] == "CLONE_NUM_1"]
        q_hits = [
            c for c in re_layout["controls"]
            if c["description"] == "CLONE_LAMP_1" and any(s.get("siemens") == "Q62.1" for s in c["slots"])
        ]
        assert len(t_hits) == 1 and t_hits[0]["rect"]["top"] == 700, f"Text verify failed: {t_hits}"
        assert len(l_hits) == 1 and l_hits[0]["rect"]["top"] == 700
        assert len(n_hits) == 1 and n_hits[0]["rect"]["top"] == 700
        assert any(s.get("tag") == "PLC.Blocks.DB_HMI_IO_Window.TestValue" for s in n_hits[0]["slots"])
        assert len(q_hits) == 2 and all(c["rect"]["top"] == 740 for c in q_hits)

        # 验证 MFC 尾段依然可完整解析
        wins = anchor.find_windows(stream)
        re_relocs = mfc_reloc.collect_mfc_tag_relocations(stream, wins[14][0])
        assert len(re_relocs) == res2["relocated_mfc_tags"]
        print(f"[4] Save & independent reload verification PASSED (MFC tags={len(re_relocs)})")


def test_mcp_stdio_schema() -> None:
    """验证 MCP stdio JSON-RPC 暴露 hmi_clone_widgets 工具。"""
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "mcp_server.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in reqs).encode("utf-8")
        out_bytes, err_bytes = proc.communicate(payload, timeout=15)
        lines = [ln for ln in out_bytes.decode("utf-8").splitlines() if ln.strip()]
        assert len(lines) == 2, f"Unexpected response: {err_bytes.decode('utf-8', errors='replace')}"
        tools = [t["name"] for t in json.loads(lines[1])["result"]["tools"]]
        assert "hmi_clone_widgets" in tools
        print(f"[5] MCP stdio tools/list PASSED ({len(tools)} tools, includes hmi_clone_widgets)")
    finally:
        proc.kill()


if __name__ == "__main__":
    if CMTP_514 and CMTP_514_BAK1:
        test_ebpro_ground_truth_tail()
    if CMTP_511:
        test_clone_three_types_and_save()
    test_mcp_stdio_schema()
    print("\nALL CLONE TESTS PASSED!")

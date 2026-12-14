"""端到端自检脚本：验证扩展后的 ebpro-hmi-mcp 在真实工程与 IO 表上的全部能力。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import mcp_server  # noqa: E402

CMTP = os.environ.get("EBPRO_TEST_CMTP") or (sys.argv[1] if len(sys.argv) > 1 else "")
IO_XLSX = os.environ.get("EBPRO_TEST_IO_XLSX") or (sys.argv[2] if len(sys.argv) > 2 else "")
TEST_WINDOW = os.environ.get("EBPRO_TEST_WINDOW") or (sys.argv[3] if len(sys.argv) > 3 else "")

if not CMTP or not IO_XLSX:
    raise SystemExit(
        "用法: python tools/test_extended_mcp.py <project.cmtp> <io_table.xlsx> [window_title]\n"
        "或设置环境变量 EBPRO_TEST_CMTP / EBPRO_TEST_IO_XLSX / EBPRO_TEST_WINDOW"
    )


def main() -> None:
    t0 = time.perf_counter()

    # 1. hmi_verify
    ver = mcp_server.tool_verify({"file": CMTP})
    assert ver["repack_identical"] is True, f"Roundtrip failed: {ver}"
    print(f"[1] hmi_verify OK ({time.perf_counter()-t0:.2f}s): bytes={ver['bytes']}, identical=True")

    # 2. hmi_open + hmi_list_windows
    t1 = time.perf_counter()
    opened = mcp_server.tool_open({"file": CMTP})
    wins = mcp_server.tool_list_windows({})
    print(f"[2] hmi_open + list_windows OK ({time.perf_counter()-t1:.2f}s): total_windows={opened['window_count']}")
    assert opened["window_count"] >= 1

    # 3. hmi_inspect_window
    target_win = TEST_WINDOW or wins["windows"][0]["title"]
    t2 = time.perf_counter()
    layout = mcp_server.tool_inspect_window({"window": target_win})
    print(f"[3] hmi_inspect_window({target_win!r}) OK ({time.perf_counter()-t2:.2f}s): texts={layout['text_count']}, controls={layout['control_count']}, types={layout['type_counts']}")

    # Print sample lamps with colors & nearby_texts
    lamps = [c for c in layout["controls"] if c["part_type"] == "0x17"]
    print(f"    Bit lamps (0x17): {len(lamps)} found. Sample 5:")
    for lp in lamps[:5]:
        app = lp.get("appearance", {})
        st_colors = [(s["state"], s["color"], s.get("hex", "")) for s in app.get("states", [])]
        nearby = {d: [x["text"] for x in arr[:2]] for d, arr in lp.get("nearby_texts", {}).items()}
        print(f"      {lp['offset']} labels={lp['labels']} slots={[(s['slot'], s['device'], s.get('siemens', s['address'])) for s in lp['slots']]} colors={st_colors} nearby={nearby}")

    switches = [c for c in layout["controls"] if c["part_type"] in ("0x19", "0x1B")]
    print(f"    Switches (0x19/0x1B): {len(switches)} found. Sample 3:")
    for sw in switches[:3]:
        nearby = {d: [x["text"] for x in arr[:2]] for d, arr in sw.get("nearby_texts", {}).items()}
        print(f"      {sw['offset']} {sw['part_type']} labels={sw['labels']} slots={[(s['slot'], s['device'], s.get('siemens', s['address']), s.get('tag', '')) for s in sw['slots']]} nearby={nearby}")

    # 4. hmi_list_embedded_tags
    tags = mcp_server.tool_list_embedded_tags({})
    print(f"[4] hmi_list_embedded_tags OK: devices={tags['devices']}, udts={list(tags['udts'].keys())}, blocks={list(tags['blocks'].keys())}, total_members={tags['total_members']}")
    assert tags["udt_count"] >= 4
    assert tags["block_count"] >= 1

    # 5. hmi_lookup_io
    io_sum = mcp_server.tool_lookup_io({"io_file": IO_XLSX})
    print(f"[5] hmi_lookup_io summary OK: total={io_sum['total']}, sheets={io_sum['sheets']}, equipment={io_sum['equipment_count']}")
    io_hits = mcp_server.tool_lookup_io({"io_file": IO_XLSX, "query": "EX 过渡"})
    print(f"    query 'EX 过渡': {io_hits['count']} hits, top 3:")
    for h in io_hits["matches"][:3]:
        print(f"      sheet={h.get('sheet')} addr={h.get('address')} name={h.get('name')} equip={h.get('equipment')} eb={h.get('eb')}")
    assert io_hits["count"] >= 2

    # 6. hmi_set_widgets (BL + TS dual-slot + SB symbolic tag) + hmi_save + reopen verify
    lamp0 = lamps[0]
    ts0 = next(c for c in switches if c["part_type"] == "0x1B")
    sb0 = next(c for c in switches if c["part_type"] == "0x19")

    edit_res = mcp_server.tool_set({
        "items": [
            {
                "offset": lamp0["offset"],
                "slot": 0,
                "siemens_address": "I50.6",
                "new_description": "TEST_LAMP_M100_OVL",
            },
            {
                "offset": ts0["offset"],
                "slots": [
                    {"slot": 0, "siemens_address": "DB200.DBX102.6"},
                    {"slot": 1, "siemens_address": "Q50.2"},
                ],
            },
            {
                "offset": sb0["offset"],
                "slot": 0,
                "tag": "PLC.Blocks.DB_HMI_IO_Window.HMI_IO_State[0]",
                "device": "Siemens S7-1200/S7-1500",
            },
        ]
    })
    print(f"[6] hmi_set_widgets OK: updated_widgets={edit_res['updated_widgets']}, updated_fields={edit_res['updated_fields']}")

    with tempfile.TemporaryDirectory() as td:
        out_cmtp = str(Path(td) / "test_modified.cmtp")
        saved = mcp_server.tool_save({"out_path": out_cmtp})
        print(f"    hmi_save OK (self-verified!): bytes={saved['bytes']}, delta={saved['stream_delta']}, sha256={saved['sha256'][:16]}...")

        # Re-open saved file independently and verify values
        re_open = mcp_server.tool_open({"file": out_cmtp})
        re_layout = mcp_server.tool_inspect_window({"file": out_cmtp, "window": target_win, "include_colors": False, "include_texts": False})
        found_lamp = [c for c in re_layout["controls"] if c["description"] == "TEST_LAMP_M100_OVL"]
        assert len(found_lamp) == 1
        assert found_lamp[0]["slots"][0]["siemens"] == "I50.6"
        found_sb = [c for c in re_layout["controls"] if any(s.get("tag") == "PLC.Blocks.DB_HMI_IO_Window.HMI_IO_State[0]" for s in c["slots"])]
        assert len(found_sb) == 1
        print("    Independent reopen verification PASSED!")

    # 7. MCP stdio JSON-RPC test (newline-delimited framing)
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
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "hmi_lookup_io", "arguments": {"io_file": IO_XLSX, "query": "M100"}}},
        ]
        payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in reqs).encode("utf-8")
        out_bytes, err_bytes = proc.communicate(payload, timeout=15)
        lines = [ln for ln in out_bytes.decode("utf-8").splitlines() if ln.strip()]
        assert len(lines) == 3, f"Expected 3 responses, got {len(lines)}: {err_bytes.decode('utf-8', errors='replace')}"
        r_init, r_list, r_call = [json.loads(ln) for ln in lines]
        tool_names = [t["name"] for t in r_list["result"]["tools"]]
        assert "hmi_inspect_window" in tool_names and "hmi_lookup_io" in tool_names and "hmi_list_embedded_tags" in tool_names
        assert r_call["result"]["isError"] is False
        print(f"[7] MCP stdio JSON-RPC OK: {len(tool_names)} tools exposed: {tool_names}")
    finally:
        proc.kill()

    print("\nALL TESTS PASSED!")


if __name__ == "__main__":
    main()

"""End-to-end tests for SpiceAgent runner, sweeps, CLI, and MCP stdio server."""

from __future__ import annotations

import io
import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from spiceagent.server import SpiceAgentServer

_FAKE_NGSPICE_SCRIPT = """#!{python_exe}
import math
import re
import struct
import sys
from pathlib import Path

args = sys.argv[1:]
if "--version" in args:
    print("ngspice-43 fake test harness")
    sys.exit(0)

raw_path = None
log_path = None
netlist_path = None
i = 0
while i < len(args):
    if args[i] == "-r" and i + 1 < len(args):
        raw_path = Path(args[i + 1])
        i += 2
    elif args[i] == "-o" and i + 1 < len(args):
        log_path = Path(args[i + 1])
        i += 2
    elif args[i] == "-b":
        i += 1
    else:
        netlist_path = Path(args[i])
        i += 1

text = netlist_path.read_text(encoding="utf-8") if netlist_path else ""
params = {{}}
for line in text.splitlines():
    if line.strip().lower().startswith(".param"):
        for k, v in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)=([^\\s]+)", line):
            try:
                params[k.lower()] = float(v)
            except ValueError:
                pass

if "TRIGGER_ERROR" in text:
    msg = "Error: singular matrix detected during DC analysis"
    if log_path:
        log_path.write_text(msg + "\\n", encoding="utf-8")
    print(msg, file=sys.stderr)
    sys.exit(1)

def write_binary_raw(path, plotname, is_complex, variables, rows):
    flag = "complex" if is_complex else "real"
    hdr = [
        "Title: Fake ngspice run",
        "Date: Fri Nov 27 05:55:00 2026",
        f"Plotname: {{plotname}}",
        f"Flags: {{flag}}",
        f"No. Variables: {{len(variables)}}",
        f"No. Points: {{len(rows)}}",
        "Variables:",
    ]
    for idx, (name, vtype) in enumerate(variables):
        hdr.append(f"\\t{{idx}}\\t{{name}}\\t{{vtype}}")
    hdr.append("Binary:")
    buf = bytearray(("\\n".join(hdr) + "\\n").encode("ascii"))
    for row in rows:
        for val in row:
            if is_complex:
                c = complex(val)
                buf.extend(struct.pack("=2d", c.real, c.imag))
            else:
                buf.extend(struct.pack("=d", float(val)))
    path.write_bytes(bytes(buf))

lower = text.lower()
if ".ac " in lower:
    cload = params.get("cload", 50e-15)
    fc = 1.0 / (2.0 * math.pi * 10e3 * max(cload, 1e-16))
    freqs = [10 ** (2 + 0.25 * k) for k in range(33)]
    rows = [[complex(f, 0.0), -12.0 / complex(1.0, f / fc)] for f in freqs]
    write_binary_raw(raw_path, "AC Analysis", True, [("frequency", "frequency"), ("v(out)", "voltage")], rows)
elif "current mirror" in lower:
    vdd = params.get("vdd", 1.8)
    iref = params.get("iref", 20e-6)
    w_ref = params.get("w_ref", 2e-6)
    w_out = params.get("w_out", 2e-6)
    ratio = w_out / max(w_ref, 1e-12)
    is_pmos = "pmos current mirror" in lower
    rows = []
    for k in range(181):
        vout = k * (vdd / 180.0)
        knee = 0.22
        if is_pmos:
            vds = vdd - vout
            sat = 1.0 if vds >= knee else (vds / knee) * (2.0 - vds / knee)
            iout = iref * ratio * sat * (1.0 + 0.015 * (vds - 0.9))
        else:
            sat = 1.0 if vout >= knee else (vout / knee) * (2.0 - vout / knee)
            iout = iref * ratio * sat * (1.0 + 0.015 * (vout - 0.9))
        rows.append([vout, iout])
    write_binary_raw(raw_path, "DC transfer characteristic", False, [("v(out)", "voltage"), ("i(vmeas)", "current")], rows)
else:
    vdd = params.get("vdd", 1.8)
    wn = params.get("wn", 1e-6)
    wp = params.get("wp", 2.4e-6)
    # Model V_M shifting cleanly with sqrt(wp / wn)
    ratio = math.sqrt(max(wp, 1e-12) / max(wn, 1e-12))
    vm = vdd * (0.32 + 0.18 * min(ratio, 2.5))
    vm = max(0.2, min(vdd - 0.2, vm))
    rows = []
    for k in range(181):
        vin = k * (vdd / 180.0)
        vout = vdd * 0.5 * (1.0 - math.tanh(18.0 * (vin - vm)))
        rows.append([vin, vout])
    write_binary_raw(raw_path, "DC transfer characteristic", False, [("v(in)", "voltage"), ("v(out)", "voltage")], rows)

if log_path:
    log_path.write_text("Doing analysis at TEMP = 27.000000\\n", encoding="utf-8")
sys.exit(0)
"""


class ServerAndSweepsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self._tmp.name)
        self.fake_bin = self.workdir / "fake_ngspice.py"
        self.fake_bin.write_text(
            _FAKE_NGSPICE_SCRIPT.format(python_exe=sys.executable),
            encoding="utf-8",
        )
        self.fake_bin.chmod(self.fake_bin.stat().st_mode | stat.S_IXUSR)
        self.server = SpiceAgentServer(workspace_dir=self.workdir, ngspice_bin=str(self.fake_bin))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_check_ngspice_and_run_netlist(self) -> None:
        check = self.server.call_tool("check_ngspice", {})
        self.assertFalse(check["isError"])
        self.assertTrue(check["structuredContent"]["available"])
        self.assertIn("ngspice-43", check["structuredContent"]["version"])

        sim = self.server.call_tool(
            "run_spice_netlist",
            {
                "netlist": "* Simple inverter\n.param wn=1u wp=2.4u\n.end\n",
                "parameters": {"wp": "3u"},
                "max_points": 5,
            },
        )
        self.assertFalse(sim["isError"])
        payload = sim["structuredContent"]
        self.assertTrue(payload["success"])
        self.assertEqual(len(payload["plots"]), 1)
        self.assertEqual(len(payload["plots"][0]["data"]["v(out)"]), 5)

    def test_error_propagation_from_ngspice(self) -> None:
        sim = self.server.call_tool(
            "run_spice_netlist",
            {"netlist": "* Bad circuit\nTRIGGER_ERROR\n.end\n"},
        )
        self.assertFalse(sim["isError"])
        payload = sim["structuredContent"]
        self.assertFalse(payload["success"])
        self.assertTrue(any("singular matrix" in err.lower() for err in payload["errors"]))

    def test_analyze_cmos_inverter_sweep_and_ac(self) -> None:
        res = self.server.call_tool(
            "analyze_cmos_inverter",
            {
                "wn": "1u",
                "vdd": 1.8,
                "target_v_m": 0.9,
                "sweep": {"wp": ["1u", "2.4u", "4u"]},
                "include_ac": True,
            },
        )
        self.assertFalse(res["isError"])
        data = res["structuredContent"]
        dc_sweep = data["dc_sweep"]
        self.assertEqual(dc_sweep["total_points"], 3)
        self.assertEqual(dc_sweep["succeeded_points"], 3)
        self.assertIsNotNone(dc_sweep["best_point"])
        self.assertAlmostEqual(dc_sweep["best_point"]["parameters"]["wp"], 1e-6)
        self.assertIn("ac_analysis", data)
        self.assertTrue(data["ac_analysis"]["success"])
        self.assertGreater(data["ac_analysis"]["metrics"]["dc_gain_db"], 20.0)
        self.assertIsNotNone(data["ac_analysis"]["metrics"]["f_3db_hz"])

    def test_analyze_current_mirror_sweep(self) -> None:
        res = self.server.call_tool(
            "analyze_current_mirror",
            {
                "w_ref": "2u",
                "iref": "20u",
                "expected_ratio": 2.0,
                "sweep": {"w_out": ["2u", "4u", "6u"]},
                "polarity": "pmos",
            },
        )
        self.assertFalse(res["isError"])
        sweep = res["structuredContent"]["sweep"]
        self.assertEqual(sweep["succeeded_points"], 3)
        best = sweep["best_point"]
        self.assertAlmostEqual(best["parameters"]["w_out"], 4e-6)
        self.assertLess(abs(best["metrics"]["ratio_error_pct"]), 1.0)
        self.assertIsNotNone(best["metrics"]["v_out_max_compliance"])
        self.assertIsNotNone(best["metrics"]["output_resistance_ohm"])

    def test_stdio_jsonrpc_newline_and_lsp_framing(self) -> None:
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "resources/list"},
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "resources/read",
                "params": {"uri": "spiceagent://testbenches/cmos_inverter_dc"},
            },
        ]
        stdin_bytes = ("\n".join(json.dumps(r) for r in requests) + "\n").encode("utf-8")
        out_buf = io.BytesIO()
        self.server.serve_stdio(stdin=io.BytesIO(stdin_bytes), stdout=out_buf)

        lines = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
        self.assertEqual([msg["id"] for msg in lines], [1, 2, 3, 4])
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "spiceagent")
        tool_names = {t["name"] for t in lines[1]["result"]["tools"]}
        self.assertIn("analyze_cmos_inverter", tool_names)
        self.assertIn("analyze_current_mirror", tool_names)
        self.assertEqual(len(lines[2]["result"]["resources"]), 3)
        self.assertIn(".dc Vin", lines[3]["result"]["contents"][0]["text"])

        # Also test Content-Length LSP framing
        ping_body = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}).encode("utf-8")
        lsp_in = f"Content-Length: {len(ping_body)}\r\n\r\n".encode("ascii") + ping_body
        lsp_out = io.BytesIO()
        self.server.serve_stdio(stdin=io.BytesIO(lsp_in), stdout=lsp_out)
        raw_resp = lsp_out.getvalue().decode("utf-8")
        self.assertTrue(raw_resp.startswith("Content-Length:"))
        self.assertIn('"id": 99', raw_resp)


if __name__ == "__main__":
    unittest.main()

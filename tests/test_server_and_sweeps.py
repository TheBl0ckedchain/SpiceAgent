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


    def test_mirror_sweep_uses_netlist_param_defaults_for_expected_ratio(self) -> None:
        from spiceagent.testbenches import build_current_mirror_netlist

        res = self.server.call_tool(
            "run_parameter_sweep",
            {
                "netlist": build_current_mirror_netlist(w_ref="2u"),
                "parameters": {"w_out": ["2u", "4u"]},
                "analysis": "current_mirror",
            },
        )
        self.assertFalse(res["isError"])
        points = res["structuredContent"]["points"]
        self.assertEqual([p["metrics"]["expected_ratio"] for p in points], [1.0, 2.0])
        self.assertTrue(all(abs(p["metrics"]["ratio_error_pct"]) < 5.0 for p in points))

    def test_mirror_ratio_param_warning_and_validation(self) -> None:
        mirror = "* NMOS current mirror\n.param n=1 iref=20u w_ref=2u\n.end\n"
        res = self.server.call_tool(
            "run_parameter_sweep",
            {"netlist": mirror, "parameters": {"n": [1, 2]}, "analysis": "current_mirror"},
        )["structuredContent"]
        # w_out is unknown here, so the ratio silently defaulting to 1 must be flagged.
        self.assertTrue(all(p["metrics"]["expected_ratio_source"] == "default" for p in res["points"]))
        self.assertIn("expected_ratio_param", res["points"][0]["metrics"]["warning"])
        self.assertEqual(res["points"][0]["metrics"]["i_ref_source"], "netlist:iref")

        # Metric-config mistakes abort the sweep at the first point instead of being
        # repeated for every point after all simulations ran.
        res = self.server.call_tool(
            "run_parameter_sweep",
            {
                "netlist": mirror,
                "parameters": {"n": [1, 2, 3]},
                "analysis": "current_mirror",
                "metric_config": {"expected_ratio_param": "ratio"},
            },
        )
        self.assertTrue(res["isError"])
        self.assertIn("Sweep aborted at point 0", res["content"][0]["text"])
        self.assertIn("known: iref, n, w_ref", res["content"][0]["text"])

        res = self.server.call_tool(
            "run_parameter_sweep",
            {"netlist": mirror, "parameters": {"n": [1]}, "analysis": "current_mirror",
             "metric_config": {"iout_var": "i(nope)"}},
        )
        self.assertTrue(res["isError"])
        self.assertIn("'i(nope)' not found", res["content"][0]["text"])

    def test_sweep_best_point_criterion_and_bad_analysis(self) -> None:
        res = self.server.call_tool(
            "run_parameter_sweep",
            {"netlist": "* inv\n.param wp=1u\n.end\n", "parameters": {"wp": [1e-6, 2e-6]},
             "metric_config": {"sample_at": 0.9}},
        )["structuredContent"]
        self.assertIsNone(res["best_point"])
        self.assertIsNone(res["best_point_criterion"])
        sample = res["points"][0]["metrics"]["plots"][0]["samples"][0]
        self.assertEqual(sample["at"], 0.9)
        self.assertIsInstance(sample["v(out)"], float)

        bad = self.server.call_tool(
            "run_parameter_sweep",
            {"netlist": "* inv\n.end\n", "parameters": {"wp": [1]}, "analysis": "inverter"},
        )
        self.assertTrue(bad["isError"])
        self.assertIn("Unsupported sweep analysis mode", bad["content"][0]["text"])

    def test_allow_path_extends_confinement(self) -> None:
        with tempfile.TemporaryDirectory() as extra:
            netlist = Path(extra) / "ok.cir"
            netlist.write_text("* outside\n.end\n", encoding="utf-8")
            server = SpiceAgentServer(
                workspace_dir=self.workdir, ngspice_bin=str(self.fake_bin), allowed_paths=[extra]
            )
            ok = server.call_tool("run_spice_netlist", {"netlist_path": str(netlist)})
            self.assertFalse(ok["isError"], ok["content"])
            denied = server.call_tool("parse_raw_file", {"raw_path": "/etc/passwd"})
            self.assertTrue(denied["isError"])
            self.assertIn("--allow-path", denied["content"][0]["text"])

    def test_tool_schema_documents_metric_config(self) -> None:
        tools = {t["name"]: t for t in self.server.handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
        cfg = tools["run_parameter_sweep"]["inputSchema"]["properties"]["metric_config"]["properties"]
        for key in ("iout_var", "iref_var", "expected_ratio_param", "nominal_vout", "sample_at", "target_v_m"):
            self.assertIn(key, cfg)
        self.assertIn("75%", cfg["nominal_vout"]["description"])
        self.assertIn("sample_at", tools["run_spice_netlist"]["inputSchema"]["properties"])

    def _serve_lines(self, lines: list[str]) -> list[object]:
        stdin_bytes = ("\n".join(lines) + "\n").encode("utf-8")
        out_buf = io.BytesIO()
        self.server.serve_stdio(stdin=io.BytesIO(stdin_bytes), stdout=out_buf)
        return [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]

    def test_malformed_and_batch_messages_do_not_kill_server(self) -> None:
        responses = self._serve_lines(
            [
                "{not json",
                json.dumps([1, 2]),
                json.dumps("hello"),
                json.dumps([]),
                json.dumps([
                    {"jsonrpc": "2.0", "id": 10, "method": "ping"},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 11, "method": "nope"},
                ]),
                json.dumps({"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": [1]}),
                json.dumps({"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "bogus"}}),
                json.dumps({"jsonrpc": "2.0", "id": 14, "method": "resources/read", "params": {"uri": "x://y"}}),
                json.dumps({"jsonrpc": "2.0", "id": 15, "result": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 16, "method": "ping"}),
            ]
        )
        self.assertEqual(responses[0]["error"]["code"], -32700)
        self.assertEqual([r["error"]["code"] for r in responses[1]], [-32600, -32600])
        self.assertEqual(responses[2]["error"]["code"], -32600)
        self.assertEqual(responses[3]["error"]["code"], -32600)
        batch = responses[4]
        self.assertEqual([r["id"] for r in batch], [10, 11])
        self.assertEqual(batch[0]["result"], {})
        self.assertEqual(batch[1]["error"]["code"], -32601)
        self.assertEqual(responses[5]["error"]["code"], -32602)
        self.assertEqual(responses[6]["error"]["code"], -32602)
        self.assertIn("Unknown tool", responses[6]["error"]["message"])
        self.assertEqual(responses[7]["error"]["code"], -32602)
        # The client "response" (id 15, no method) gets no reply; the server is still alive.
        self.assertEqual(responses[8], {"jsonrpc": "2.0", "id": 16, "result": {}})
        self.assertEqual(len(responses), 9)

    def test_protocol_version_negotiation(self) -> None:
        def negotiate(version: object) -> str:
            resp = self.server.handle_jsonrpc(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": version}}
            )
            return resp["result"]["protocolVersion"]

        self.assertEqual(negotiate("2024-11-05"), "2024-11-05")
        self.assertEqual(negotiate("2025-06-18"), "2025-06-18")
        self.assertEqual(negotiate("1999-01-01"), "2025-06-18")
        self.assertEqual(negotiate(None), "2025-06-18")

    def test_paths_are_confined_to_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as outside:
            outside_file = Path(outside) / "evil.cir"
            outside_file.write_text("* outside\n.end\n", encoding="utf-8")
            for path in (str(outside_file), f"../{Path(outside).name}/evil.cir"):
                res = self.server.call_tool("run_spice_netlist", {"netlist_path": path})
                self.assertTrue(res["isError"], path)
                self.assertIn("outside the allowed directories", res["content"][0]["text"])
            res = self.server.call_tool("parse_raw_file", {"raw_path": "/etc/passwd"})
            self.assertTrue(res["isError"])
            res = self.server.call_tool("analyze_cmos_inverter", {"include_path": "/etc/hosts"})
            self.assertTrue(res["isError"])

            permissive = SpiceAgentServer(
                workspace_dir=self.workdir, ngspice_bin=str(self.fake_bin), allow_outside_workspace=True
            )
            res = permissive.call_tool("run_spice_netlist", {"netlist_path": str(outside_file)})
            self.assertFalse(res["isError"])
            self.assertTrue(res["structuredContent"]["success"])

    def test_old_run_directories_are_pruned(self) -> None:
        server = SpiceAgentServer(workspace_dir=self.workdir, ngspice_bin=str(self.fake_bin), max_runs=3)
        for _ in range(6):
            res = server.call_tool("run_spice_netlist", {"netlist": "* inv\n.end\n", "include_data": False})
            self.assertTrue(res["structuredContent"]["success"])
        run_dirs = [d for d in server.runs_dir.iterdir() if d.is_dir()]
        self.assertEqual(len(run_dirs), 3)
        # The directory of the latest run must survive pruning.
        latest = Path(res["structuredContent"]["netlist_path"]).parent
        self.assertTrue(latest.is_dir())


if __name__ == "__main__":
    unittest.main()

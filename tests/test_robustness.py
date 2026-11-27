"""Regression tests for the acceptance-report findings (safety, validation, budgets, metrics)."""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path

from spiceagent.metrics import extract_ac_metrics
from spiceagent.models import RawPlot, RawVariable
from spiceagent.netlist import known_parameter_names, unknown_parameters
from spiceagent.response import fit_sweep_payload, json_size
from spiceagent.runner import find_ngspice, parse_spice_log
from spiceagent.safety import NetlistPolicyError, scan_netlist
from spiceagent.server import SpiceAgentServer
from spiceagent.sweeps import MetricConfigError, sample_plot, validate_objective

_HAS_NGSPICE = find_ngspice() is not None

_RC = "* RC\nVin in 0 DC 0 AC 1\nR1 in out {r}\nC1 out 0 159.155n\n.param r=1k\n.ac dec 20 10 100k\n.end\n"


class SafetyPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = self.root / "ws"
        self.outside = self.root / "outside"
        self.ws.mkdir()
        self.outside.mkdir()
        (self.outside / "secret.lib").write_text(".model nch nmos level=1\n", encoding="utf-8")
        self.allowed = lambda p: p.resolve().is_relative_to(self.ws.resolve())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_control_block_rejected_unless_allowed(self) -> None:
        net = "* t\nR1 a 0 1k\n.control\nshell touch pwned\n.endc\n.end\n"
        with self.assertRaisesRegex(NetlistPolicyError, ".control"):
            scan_netlist(net, self.ws)
        scan_netlist(net, self.ws, allow_control=True)
        with self.assertRaisesRegex(NetlistPolicyError, "ng_script"):
            scan_netlist("*ng_script\nshell ls\n", self.ws)
        # Commented-out .control is fine.
        scan_netlist("* t\n* .control\nR1 a 0 1k ; .control\n.end\n", self.ws)

    def test_include_outside_roots_rejected_direct_nested_and_file_param(self) -> None:
        with self.assertRaisesRegex(NetlistPolicyError, "outside the allowed"):
            scan_netlist(f'* t\n.include "{self.outside / "secret.lib"}"\n.end\n', self.ws, is_path_allowed=self.allowed)
        with self.assertRaisesRegex(NetlistPolicyError, "outside the allowed"):
            scan_netlist("* t\n.lib ../outside/secret.lib tt\n.end\n", self.ws, is_path_allowed=self.allowed)
        # Nested: an allowed include that itself reaches outside.
        (self.ws / "wrapper.inc").write_text(f".include {self.outside / 'secret.lib'}\n", encoding="utf-8")
        with self.assertRaisesRegex(NetlistPolicyError, "wrapper.inc line 1"):
            scan_netlist("* t\n.include wrapper.inc\n.end\n", self.ws, is_path_allowed=self.allowed)
        with self.assertRaisesRegex(NetlistPolicyError, "file="):
            scan_netlist(f"* t\nA1 in out filesrc\n.model filesrc filesource file={self.outside}/x.txt\n.end\n",
                         self.ws, is_path_allowed=self.allowed)
        # Inside the workspace (and .lib section headers) are fine; included texts are returned.
        (self.ws / "m.lib").write_text(".lib tt\n.param vt0=0.4\n.endl\n", encoding="utf-8")
        scan = scan_netlist("* t\n.lib m.lib tt\n.end\n", self.ws, is_path_allowed=self.allowed)
        self.assertIn("vt0", scan.combined_text)

    def test_server_rejects_control_and_outside_include(self) -> None:
        server = SpiceAgentServer(workspace_dir=self.ws, ngspice_bin="/nonexistent/ngspice")
        res = server.call_tool("run_spice_netlist", {"netlist": "* t\n.control\nshell id\n.endc\n.end\n"})
        self.assertTrue(res["isError"])
        self.assertIn("--allow-control", res["content"][0]["text"])
        res = server.call_tool(
            "run_parameter_sweep",
            {"netlist": f"* t\n.include {self.outside / 'secret.lib'}\n.param r=1\n.end\n", "parameters": {"r": [1]}},
        )
        self.assertTrue(res["isError"])
        self.assertIn("outside the allowed", res["content"][0]["text"])
        res = server.call_tool("analyze_cmos_inverter", {"model_card": ".control\nshell id\n.endc"})
        self.assertTrue(res["isError"])


class ValidationTests(unittest.TestCase):
    def test_known_parameter_names(self) -> None:
        text = "* t\n.param wn=1u l_n=180n\nM1 d g 0 0 nch w={wn*2} l='l_n'\nR1 a b 1k\n.end\n"
        self.assertEqual(known_parameter_names(text) >= {"wn", "l_n"}, True)
        self.assertNotIn("k", known_parameter_names(text))
        self.assertEqual(unknown_parameters(text, ["WN", "wp"]), ["wp"])

    def test_parse_spice_log_joins_details_and_promotes_ignored_lines(self) -> None:
        log = (
            "Error on line 4 or its substitute:\n"
            "    r1 in out\n"
            "    could not find a valid modelname\n"
            "Warning: r2 is not a valid resistor instance line, ignored!\n"
            "Warning: singular matrix: check node x\n"
        )
        errors, warnings = parse_spice_log(log)
        self.assertTrue(any("r1 in out" in e and "modelname" in e for e in errors))
        self.assertTrue(any("ignored" in e for e in errors))
        self.assertTrue(any("singular matrix" in w for w in warnings))

    def test_validate_objective(self) -> None:
        self.assertEqual(validate_objective({"metric": "f_3db_hz", "goal": "max"})["goal"], "max")
        with self.assertRaises(ValueError):
            validate_objective({"metric": "v_m", "goal": "target"})
        with self.assertRaises(ValueError):
            validate_objective({"metric": "v_m", "goal": "best"})
        self.assertTrue(issubclass(MetricConfigError, ValueError))


class MetricAccuracyTests(unittest.TestCase):
    def test_f3db_is_half_power_point(self) -> None:
        fc = 1000.0
        freqs = [10 ** (1 + i / 200) for i in range(801)]
        h = [1 / complex(1, f / fc) for f in freqs]
        m = extract_ac_metrics(freqs, h)
        self.assertAlmostEqual(m.f_3db_hz, fc, delta=fc * 0.002)

    def test_sample_plot_interpolates_ac_on_log_frequency(self) -> None:
        fc = 1000.0
        freqs = [10 ** (1 + k / 5) for k in range(21)]  # 5 points per decade, like `.ac dec 5`
        plot = RawPlot(
            title="t", date="d", plotname="AC Analysis", flags=["complex"],
            variables=[RawVariable(0, "frequency", "frequency"), RawVariable(1, "v(out)", "voltage")],
            n_points=len(freqs),
            data={"frequency": [complex(f, 0) for f in freqs], "v(out)": [1 / complex(1, f / fc) for f in freqs]},
        )
        res = sample_plot(plot, [1000.0, 500.0])  # 1k lies between grid points 631 and 1585
        at_fc, at_500 = (s["v(out)"] for s in res["samples"])
        self.assertAlmostEqual(at_fc["db"], -3.0103, delta=0.05)
        self.assertAlmostEqual(at_fc["phase_deg"], -45.0, delta=0.5)
        self.assertAlmostEqual(at_500["db"], 20 * math.log10(1 / math.hypot(1, 0.5)), delta=0.1)
        self.assertEqual(res.get("interpolation"), "log-frequency (dB, phase)")


class ResponseBudgetTests(unittest.TestCase):
    def _sweep(self, n: int) -> dict:
        points = [
            {"index": i, "parameters": {"w": i * 1e-6}, "success": i != 7, "raw_path": f"/runs/{i}/out.raw",
             "errors": [] if i != 7 else ["boom"],
             "metrics": {"v_m": 0.9 + i * 1e-9, "max_dc_gain": 12.345678901234, "nm_l": 0.7}}
            for i in range(n)
        ]
        return {"total_points": n, "successful_points": n - 1, "points": points,
                "best_point": points[min(42, n - 1)], "best_point_criterion": "x"}

    def test_small_payload_untouched_but_saved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = fit_sweep_payload(self._sweep(3), result_path=Path(tmp) / "r.json")
            self.assertNotIn("detail", out)
            self.assertIn("raw_path", out["points"][0])
            self.assertEqual(json.loads(Path(out["full_result_path"]).read_text())["total_points"], 3)

    def test_large_payload_compacted_then_subsampled_keeping_best_and_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = {"dc_sweep": self._sweep(2000), "target_v_m": 0.9}
            out = fit_sweep_payload(payload, result_path=Path(tmp) / "r.json", budget=20_000)
            self.assertLessEqual(json_size(out), 20_000)
            sweep = out["dc_sweep"]
            self.assertEqual(sweep["detail"], "compact")
            idx = {p["index"] for p in sweep["points"]}
            self.assertIn(42, idx)
            self.assertIn(7, idx)
            self.assertEqual(sweep["points_truncated"]["total"], 2000)
            self.assertEqual(sweep["best_point"], {"index": 42, "parameters": {"w": 42e-6}})
            full = json.loads(Path(out["full_result_path"]).read_text())
            self.assertEqual(len(full["dc_sweep"]["points"]), 2000)

    def test_fields_and_full_detail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = fit_sweep_payload(self._sweep(3), result_path=Path(tmp) / "r.json", fields=["V_M"])
            self.assertEqual(set(out["points"][0]["metrics"]), {"v_m"})
            out = fit_sweep_payload(self._sweep(3), result_path=Path(tmp) / "r.json", detail="full", fields=["nm_l"])
            self.assertIn("raw_path", out["points"][0])
            self.assertEqual(set(out["points"][0]["metrics"]), {"nm_l"})
            with self.assertRaises(ValueError):
                fit_sweep_payload(self._sweep(3), result_path=Path(tmp) / "r.json", detail="tiny")


@unittest.skipUnless(_HAS_NGSPICE, "ngspice binary not available on PATH")
class LiveRobustnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.server = SpiceAgentServer(workspace_dir=self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_unknown_parameter_rejected(self) -> None:
        res = self.server.call_tool("run_spice_netlist", {"netlist": _RC, "parameters": {"rr": "2k"}})
        self.assertTrue(res["isError"])
        self.assertIn("rr", res["content"][0]["text"])
        res = self.server.call_tool("run_parameter_sweep", {"netlist": _RC, "parameters": {"c1": [1, 2]}})
        self.assertTrue(res["isError"])
        ok = self.server.call_tool("run_spice_netlist", {"netlist": _RC, "parameters": {"R": "2k"}, "include_data": False})
        self.assertFalse(ok["isError"])

    def test_ignored_element_is_failure_and_log_only_on_failure(self) -> None:
        ok = self.server.call_tool("run_spice_netlist", {"netlist": _RC, "include_data": False})["structuredContent"]
        self.assertTrue(ok["success"])
        self.assertNotIn("log", ok)
        bad = _RC.replace("C1 out 0 159.155n", "C1 out 0 159.155n\nR9 out")
        res = self.server.call_tool("run_spice_netlist", {"netlist": bad, "include_data": False})["structuredContent"]
        self.assertFalse(res["success"])
        self.assertTrue(res["errors"])
        self.assertIn("log", res)

    def test_ac_best_point_needs_objective(self) -> None:
        args = {"netlist": _RC, "parameters": {"r": ["1k", "2k", "4k"]}, "analysis": "ac"}
        res = self.server.call_tool("run_parameter_sweep", args)["structuredContent"]
        self.assertIsNone(res["best_point"])
        args["metric_config"] = {"objective": {"metric": "f_3db_hz", "goal": "max"}}
        res = self.server.call_tool("run_parameter_sweep", args)["structuredContent"]
        self.assertEqual(res["best_point"]["parameters"]["r"], 1000.0)
        self.assertAlmostEqual(res["points"][0]["metrics"]["f_3db_hz"], 1000.0, delta=10.0)

    def test_large_sweep_fits_budget(self) -> None:
        server = SpiceAgentServer(workspace_dir=self._tmp.name, max_response_chars=8000)
        res = server.call_tool(
            "run_parameter_sweep",
            {"netlist": _RC, "parameters": {"r": {"start": "1k", "stop": "10k", "points": 60}}, "analysis": "ac"},
        )
        self.assertLess(len(res["content"][0]["text"]), 9000)
        sc = res["structuredContent"]
        self.assertEqual(sc["total_points"], 60)
        self.assertTrue(Path(sc["full_result_path"]).is_file())

    def test_long_waveform_auto_downsampled(self) -> None:
        server = SpiceAgentServer(workspace_dir=self._tmp.name, max_response_chars=10_000)
        tran = "* RC tran\nVin in 0 PULSE(0 1 0 1n 1n 5u 10u)\nR1 in out 1k\nC1 out 0 1n\n.tran 1n 20u\n.end\n"
        res = server.call_tool("run_spice_netlist", {"netlist": tran})
        self.assertLess(len(res["content"][0]["text"]), 10_000)
        self.assertIn("auto_downsampled", res["structuredContent"])

    def test_inverter_gain_not_step_limited(self) -> None:
        # Hand values for the built-in Level-1 models (lambda = 0.05): about 274.7 / 92.9 / 36.08.
        res = self.server.call_tool(
            "analyze_cmos_inverter", {"sweep": {"vdd": [1.2, 1.8, 3.3]}, "dc_step": 0.05}
        )["structuredContent"]
        gains = [p["metrics"]["max_dc_gain"] for p in res["dc_sweep"]["points"]]
        for got, want in zip(gains, (274.7, 92.9, 36.08)):
            self.assertAlmostEqual(got, want, delta=want * 0.015)
        self.assertTrue(all(p["metrics"]["max_dc_gain_resolved"] for p in res["dc_sweep"]["points"]))
        self.assertTrue(Path(res["testbench_netlist"]).is_file())


if __name__ == "__main__":
    unittest.main()

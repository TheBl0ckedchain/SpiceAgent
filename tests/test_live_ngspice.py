"""Live integration tests executed against the installed ngspice binary."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from spiceagent.raw_parser import parse_raw_file
from spiceagent.runner import check_ngspice, find_ngspice, run_netlist
from spiceagent.server import SpiceAgentServer
from spiceagent.sweeps import analyze_cmos_inverter, analyze_current_mirror, run_parameter_sweep

_HAS_NGSPICE = find_ngspice() is not None


@unittest.skipUnless(_HAS_NGSPICE, "ngspice binary not available on PATH")
class LiveNgspiceIntegrationTests(unittest.TestCase):
    def test_check_ngspice_reports_real_version(self) -> None:
        info = check_ngspice()
        self.assertTrue(info["available"])
        self.assertIn("ngspice", info["version"].lower())
        self.assertNotEqual(info["version"].strip("*"), "")

    def test_rc_lowpass_ac_simulation_and_sweep(self) -> None:
        rc_netlist = """\
* RC Low-pass Filter
.param rval=1k cval=159.155n
Vin in 0 DC 0 AC 1
R1 in out {rval}
C1 out 0 {cval}
.ac dec 20 10 100k
.save v(out)
.end
"""
        with tempfile.TemporaryDirectory() as tmp:
            res = run_netlist(rc_netlist, workdir=tmp)
            self.assertTrue(res.success, msg=f"Errors: {res.errors}\nLog: {res.log}")
            self.assertEqual(len(res.plots), 1)
            self.assertTrue(res.plots[0].is_complex)

            sweep = run_parameter_sweep(
                rc_netlist,
                {"rval": ["1k", "2k"]},
                analysis="ac",
                workdir=Path(tmp) / "sweep",
            )
            self.assertEqual(sweep.succeeded_points, 2)
            # f_-3dB for 1k * 159.155n ~= 1 kHz, and for 2k ~= 500 Hz
            f_1k = sweep.points[0].metrics["f_3db_hz"]
            f_2k = sweep.points[1].metrics["f_3db_hz"]
            self.assertIsNotNone(f_1k)
            self.assertIsNotNone(f_2k)
            self.assertAlmostEqual(f_1k / 1000.0, 1.0, delta=0.05)
            self.assertAlmostEqual(f_2k / 500.0, 1.0, delta=0.05)

    def test_live_cmos_inverter_sweep_and_ac(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = analyze_cmos_inverter(
                wn="1u",
                ln="180n",
                lp="180n",
                vdd=1.8,
                sweep={"wp": ["1u", "2.4u", "4u"]},
                target_v_m=0.9,
                include_ac=True,
                workdir=tmp,
            )
        dc = res["dc_sweep"]
        self.assertEqual(dc["succeeded_points"], 3, msg=dc)
        best = dc["best_point"]
        self.assertIsNotNone(best)
        # Since kp_n = 180u and kp_p = 75u (ratio 2.4), wp=2.4u yields V_M closest to Vdd/2 = 0.9V
        self.assertAlmostEqual(best["parameters"]["wp"], 2.4e-6)
        self.assertAlmostEqual(best["metrics"]["v_m"], 0.9, delta=0.05)
        self.assertGreater(best["metrics"]["max_dc_gain"], 5.0)
        self.assertGreater(best["metrics"]["nm_h"], 0.4)
        self.assertGreater(best["metrics"]["nm_l"], 0.4)

        ac = res["ac_analysis"]
        self.assertTrue(ac["success"], msg=ac)
        self.assertGreater(ac["metrics"]["dc_gain_db"], 15.0)
        self.assertIsNotNone(ac["metrics"]["f_3db_hz"])
        self.assertGreater(ac["metrics"]["f_3db_hz"], 1e6)

    def test_live_nmos_and_pmos_current_mirrors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nmos = analyze_current_mirror(
                polarity="nmos",
                w_ref="2u",
                l_ref="500n",
                l_out="500n",
                iref="20u",
                expected_ratio=2.0,
                sweep={"w_out": ["2u", "4u", "6u"]},
                workdir=Path(tmp) / "nmos",
            )
            pmos = analyze_current_mirror(
                polarity="pmos",
                w_ref="2u",
                l_ref="500n",
                l_out="500n",
                iref="20u",
                expected_ratio=1.0,
                sweep={"w_out": ["2u", "4u"]},
                workdir=Path(tmp) / "pmos",
            )

        n_best = nmos["sweep"]["best_point"]
        self.assertEqual(nmos["sweep"]["succeeded_points"], 3)
        self.assertAlmostEqual(n_best["parameters"]["w_out"], 4e-6)
        self.assertLess(abs(n_best["metrics"]["ratio_error_pct"]), 5.0)
        self.assertIsNotNone(n_best["metrics"]["v_out_min_compliance"])
        self.assertGreater(n_best["metrics"]["output_resistance_ohm"], 1e5)

        p_best = pmos["sweep"]["best_point"]
        self.assertEqual(pmos["sweep"]["succeeded_points"], 2)
        self.assertAlmostEqual(p_best["parameters"]["w_out"], 2e-6)
        self.assertLess(abs(p_best["metrics"]["ratio_error_pct"]), 5.0)
        self.assertIsNotNone(p_best["metrics"]["v_out_max_compliance"])
        self.assertGreater(p_best["metrics"]["v_out_max_compliance"], 1.0)
        self.assertGreater(p_best["metrics"]["output_resistance_ohm"], 1e5)

    def test_live_mcp_server_and_cli_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = SpiceAgentServer(workspace_dir=tmp)
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "check_ngspice", "arguments": {}}},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "analyze_cmos_inverter",
                        "arguments": {"wn": "1u", "wp": "2.4u", "include_ac": True},
                    },
                },
            ]
            stdin_bytes = ("\n".join(json.dumps(r) for r in requests) + "\n").encode("utf-8")
            out_buf = io.BytesIO()
            server.serve_stdio(stdin=io.BytesIO(stdin_bytes), stdout=out_buf)
            responses = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
            self.assertEqual(len(responses), 3)
            self.assertTrue(responses[1]["result"]["structuredContent"]["available"])
            inv_out = responses[2]["result"]["structuredContent"]
            self.assertEqual(inv_out["dc_sweep"]["succeeded_points"], 1)
            self.assertTrue(inv_out["ac_analysis"]["success"])

            # Also verify parse_raw_file tool on the generated .raw file
            raw_path = inv_out["dc_sweep"]["best_point"]["raw_path"]
            parsed = server.call_tool("parse_raw_file", {"raw_path": raw_path, "include_data": False})
            self.assertFalse(parsed["isError"])
            self.assertEqual(parsed["structuredContent"]["plot_count"], 1)

            # Verify CLI `check` and `parse-raw`
            cli_env = {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"), "PATH": "/usr/bin:/bin"}
            cli_check = subprocess.run(
                [sys.executable, "-m", "spiceagent.cli", "check"],
                capture_output=True,
                text=True,
                env=cli_env,
                check=False,
            )
            self.assertEqual(cli_check.returncode, 0)
            cli_raw = subprocess.run(
                [sys.executable, "-m", "spiceagent.cli", "parse-raw", raw_path, "--summary"],
                capture_output=True,
                text=True,
                env=cli_env,
                check=False,
            )
            self.assertEqual(cli_raw.returncode, 0)
            self.assertIn("DC transfer characteristic", cli_raw.stdout)


    def test_relative_include_survives_parameter_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "ckt" / "lib").mkdir(parents=True)
            (ws / "ckt" / "lib" / "res.lib").write_text(".param rload=1k\n", encoding="utf-8")
            (ws / "ckt" / "divider.cir").write_text(
                "* Divider with relative include\n"
                ".include lib/res.lib\n"
                ".param rtop = 1k\n"
                "V1 in 0 DC 2\n"
                "R1 in out {rtop}\n"
                "R2 out 0 {rload}\n"
                ".dc V1 2 2 1\n"
                ".save v(out)\n"
                ".end\n",
                encoding="utf-8",
            )
            server = SpiceAgentServer(workspace_dir=ws)
            plain = server.call_tool("run_spice_netlist", {"netlist_path": "ckt/divider.cir"})
            self.assertTrue(plain["structuredContent"]["success"], plain["structuredContent"]["errors"])
            self.assertAlmostEqual(plain["structuredContent"]["plots"][0]["data"]["v(out)"][0], 1.0, places=6)

            over = server.call_tool(
                "run_spice_netlist", {"netlist_path": "ckt/divider.cir", "parameters": {"rtop": "3k"}}
            )["structuredContent"]
            self.assertTrue(over["success"], over["errors"])
            self.assertAlmostEqual(over["plots"][0]["data"]["v(out)"][0], 0.5, places=6)

            sweep = server.call_tool(
                "run_parameter_sweep",
                {"netlist_path": "ckt/divider.cir", "parameters": {"rtop": ["1k", "3k"]}},
            )["structuredContent"]
            self.assertEqual(sweep["succeeded_points"], 2, sweep["points"][0]["errors"])
            lasts = [p["metrics"]["plots"][0]["variables"]["v(out)"]["last"] for p in sweep["points"]]
            self.assertAlmostEqual(lasts[0], 1.0, places=6)
            self.assertAlmostEqual(lasts[1], 0.5, places=6)

            cli_env = {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"), "PATH": "/usr/bin:/bin"}
            cli = subprocess.run(
                [sys.executable, "-m", "spiceagent.cli", "--workspace", str(ws / "ckt"),
                 "run", str(ws / "ckt" / "divider.cir"), "--param", "rtop=3k", "--no-data"],
                capture_output=True, text=True, env=cli_env, check=False,
            )
            self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
            # The source netlist must not be overwritten by the parameterized copy.
            self.assertIn(".param rtop = 1k", (ws / "ckt" / "divider.cir").read_text(encoding="utf-8"))

    def test_inverter_vdd_sweep_tracks_supply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = analyze_cmos_inverter(sweep={"vdd": [1.2, 1.8, 3.3]}, workdir=tmp)
            self.assertEqual(res["target_v_m_rule"], "vdd/2")
            points = res["dc_sweep"]["points"]
            self.assertEqual([p["success"] for p in points], [True, True, True])
            for point in points:
                vdd = point["parameters"]["vdd"]
                m = point["metrics"]
                self.assertAlmostEqual(m["vdd"], vdd)
                self.assertAlmostEqual(m["v_oh"], vdd, places=3)
                # Symmetric default sizing => V_M ~ vdd/2, and V_IH must lie within the full VTC.
                self.assertAlmostEqual(m["v_m"], vdd / 2.0, delta=0.02 * vdd)
                self.assertLess(m["target_v_m_error"], 0.02 * vdd)
                self.assertGreater(m["v_ih"], m["v_m"])
                self.assertAlmostEqual(m["nm_h"], m["nm_l"], delta=0.03 * vdd)
            hi = points[2]["metrics"]
            self.assertGreater(hi["v_ih"], 1.8)

    def test_current_mirror_vdd_sweep_tracks_supply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = analyze_current_mirror(sweep={"vdd": [1.8, 3.3]}, workdir=tmp)
            points = res["sweep"]["points"]
            self.assertTrue(all(p["success"] for p in points))
            # Nominal V_out defaults to 75% of the swept output range, so it must follow vdd.
            for point in points:
                m = point["metrics"]
                self.assertLess(abs(m["ratio_error_pct"]), 10.0)
                self.assertIsNotNone(m["v_out_min_compliance"])
            # The DC output sweep must span the full (swept) supply, not the default 1.8 V.
            for point, vdd in zip(points, (1.8, 3.3)):
                plot = parse_raw_file(point["raw_path"])[0]
                self.assertAlmostEqual(max(plot.get_variable("v(out)")), vdd, places=6)


    def test_current_mirror_case_fixture_matches_report(self) -> None:
        """Regression for tests/current_mirror_case: the server alone must reproduce the report."""
        fixture = Path(__file__).resolve().parent / "current_mirror_case"
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            shutil.copy(fixture / "mirror_ratio.cir", ws / "mirror_ratio.cir")
            server = SpiceAgentServer(workspace_dir=ws)
            res = server.call_tool(
                "run_parameter_sweep",
                {
                    "netlist_path": "mirror_ratio.cir",
                    "parameters": {"n": {"start": 1, "stop": 4, "step": 0.25}},
                    "analysis": "current_mirror",
                    "metric_config": {
                        "iout_var": "i(vm2)",
                        "iref_var": "i(vm1)",
                        "expected_ratio_param": "n",
                        "nominal_vout": 0.9,
                        "sample_at": [0.9, 1.8],
                    },
                },
            )
            self.assertFalse(res["isError"], res["content"])
            sweep = res["structuredContent"]
            self.assertEqual(sweep["succeeded_points"], 13)
            points = sweep["points"]
            for point in points:
                n = point["parameters"]["n"]
                m = point["metrics"]
                self.assertEqual(m["expected_ratio_source"], "param:n")
                self.assertEqual(m["i_ref_source"], "trace:i(vm1)")
                self.assertAlmostEqual(m["i_ref"], 20e-6, delta=1e-12)
                self.assertAlmostEqual(m["v_out_nominal"], 0.9)
                # Report section 6: I_out = N x 20.211 uA, constant +1.06 % error, r_o = 1.034 MOhm / N.
                self.assertAlmostEqual(m["i_out_nominal"] / (n * 20.2110e-6), 1.0, delta=2e-5)
                self.assertAlmostEqual(m["ratio_error_pct"], 1.055, delta=0.005)
                self.assertAlmostEqual(m["output_resistance_ohm"] * n / 1.034e6, 1.0, delta=1e-3)
                # Compliance (5 %) is ~0.20 V for every N: below V_ov = 0.232 V, not the 0.25 V grid point.
                self.assertGreater(m["v_out_min_compliance"], 0.19)
                self.assertLess(m["v_out_min_compliance"], 0.215)
                at_09, at_18 = m["samples"]
                self.assertAlmostEqual(at_09["v(nref)"], 0.68178, places=4)
                self.assertAlmostEqual(at_18["i(vm2)"] / (n * 21.0814e-6), 1.0, delta=2e-5)
            self.assertEqual(sweep["best_point"]["parameters"]["n"], 1.0)

            # Cross-check against the report's independent .raw reader script.
            sweep_dir = Path(points[0]["raw_path"]).parents[1]
            script = subprocess.run(
                [sys.executable, "-I", str(fixture / "readraw.py"), str(sweep_dir)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(script.returncode, 0, script.stderr)
            rows = [line.split() for line in script.stdout.splitlines()[1:] if line.split()[0][0].isdigit()]
            self.assertEqual(len(rows), 13)
            for row, point in zip(rows, points):
                self.assertAlmostEqual(float(row[0]), point["parameters"]["n"])
                self.assertAlmostEqual(float(row[2]) * 1e-6, point["metrics"]["i_out_nominal"], delta=1e-10)

    def test_run_spice_netlist_sample_at(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = SpiceAgentServer(workspace_dir=tmp)
            rc = (
                "* RC\nVin in 0 DC 0 AC 1\nR1 in out 1k\nC1 out 0 159.155n\n"
                ".ac dec 50 10 100k\n.save v(out)\n.end\n"
            )
            res = server.call_tool(
                "run_spice_netlist", {"netlist": rc, "include_data": False, "sample_at": ["1k", 1e9]}
            )["structuredContent"]
            plot = res["plots"][0]
            self.assertEqual(plot["x_var"], "frequency")
            at_fc, out_of_range = plot["samples"]
            self.assertAlmostEqual(at_fc["v(out)"]["db"], -3.01, delta=0.05)
            self.assertAlmostEqual(at_fc["v(out)"]["phase_deg"], -45.0, delta=0.5)
            self.assertIsNone(out_of_range["v(out)"])


if __name__ == "__main__":
    unittest.main()

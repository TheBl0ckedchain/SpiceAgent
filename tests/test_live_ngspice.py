"""Live integration tests executed against the installed ngspice binary."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()

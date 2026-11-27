"""Tests for SPICE netlist parameter injection, sweep grids, and metrics extraction."""

from __future__ import annotations

import math
import unittest

from spiceagent.metrics import (
    extract_ac_metrics,
    extract_inverter_metrics,
    extract_mirror_metrics,
)
from spiceagent.models import RawPlot, RawVariable, downsample_indices
from spiceagent.netlist import (
    absolutize_include_paths,
    expand_sweep_grid,
    extract_param_values,
    inject_parameters,
    parse_spice_value,
)


class NetlistAndMetricsTests(unittest.TestCase):
    def test_parse_spice_values(self) -> None:
        self.assertAlmostEqual(parse_spice_value("1.8u"), 1.8e-6)
        self.assertAlmostEqual(parse_spice_value("180n"), 180e-9)
        self.assertAlmostEqual(parse_spice_value("10k"), 10e3)
        self.assertAlmostEqual(parse_spice_value("2.5meg"), 2.5e6)
        self.assertAlmostEqual(parse_spice_value("15f"), 15e-15)
        self.assertAlmostEqual(parse_spice_value("3.3m"), 3.3e-3)

    def test_inject_parameters_updates_and_inserts(self) -> None:
        netlist = (
            "* Test\n"
            ".param wn=1u wp=2u\n"
            "Mn out in 0 0 nch w={wn} l={ln}\n"
            ".end\n"
        )
        updated = inject_parameters(netlist, {"wp": "3.2u", "ln": "180n"})
        self.assertIn(".param wn=1u wp=3.2e-06", updated)
        self.assertIn(".param ln=1.8e-07", updated)
        self.assertLess(updated.index(".param ln="), updated.index(".end"))

    def test_inject_parameters_handles_spaces_braces_and_continuations(self) -> None:
        netlist = (
            "* Test\n"
            ".param wn = 1u  ratio = {wp / wn}\n"
            "+ wp=2u lp='2*ln'\n"
            ".param myf(a,b)={a+b} keep=3\n"
            ".end\n"
        )
        updated = inject_parameters(netlist, {"wp": "4u", "myf": 1})
        lines = updated.splitlines()
        self.assertIn(".param wn=1u ratio={wp / wn} wp=4e-06 lp='2*ln'", lines)
        self.assertFalse(any(line.startswith("+") for line in lines))
        # Function definitions are never treated as overridable scalars.
        self.assertIn(".param myf(a,b)={a+b} keep=3", lines)
        self.assertIn(".param myf=1", lines)

        # Untouched statements keep their original formatting (including continuations).
        same = inject_parameters(netlist, {"zz": 1})
        self.assertIn(".param wn = 1u  ratio = {wp / wn}\n+ wp=2u lp='2*ln'", same)

    def test_absolutize_include_paths(self) -> None:
        netlist = (
            ".include models.lib\n"
            ".inc \"sub dir/m.sp\"\n"
            ".lib ../pdk/corners.lib tt\n"
            ".lib tt\n"
            ".include /abs/path.lib\n"
        )
        out = absolutize_include_paths(netlist, "/work/ckt").splitlines()
        self.assertEqual(out[0], '.include "/work/ckt/models.lib"')
        self.assertEqual(out[1], '.inc "/work/ckt/sub dir/m.sp"')
        self.assertEqual(out[2], '.lib "/work/pdk/corners.lib" tt')
        self.assertEqual(out[3], ".lib tt")  # section header inside a library file
        self.assertEqual(out[4], ".include /abs/path.lib")

    def test_max_points_decimates_across_full_trace(self) -> None:
        self.assertIsNone(downsample_indices(10, None))
        self.assertIsNone(downsample_indices(10, 10))
        self.assertEqual(downsample_indices(11, 3), [0, 5, 10])
        plot = RawPlot(
            title="t", date="d", plotname="p", flags=["real"],
            variables=[RawVariable(0, "x", "voltage")], n_points=101,
            data={"x": [float(i) for i in range(101)]},
        )
        out = plot.to_dict(max_points=5)
        self.assertEqual(out["data"]["x"], [0.0, 25.0, 50.0, 75.0, 100.0])
        self.assertTrue(out["downsampled"])
        self.assertEqual(out["returned_points"], 5)

    def test_expand_sweep_grid(self) -> None:
        grid = expand_sweep_grid(
            {
                "wp": {"start": "1u", "stop": "3u", "step": "1u"},
                "vdd": [1.5, 1.8],
            }
        )
        self.assertEqual(len(grid), 6)
        self.assertAlmostEqual(grid[0]["wp"], 1e-6)
        self.assertAlmostEqual(grid[-1]["wp"], 3e-6)
        self.assertEqual(grid[-1]["vdd"], 1.8)

        log_grid = expand_sweep_grid({"f": {"start": 10, "stop": 1000, "points": 3, "scale": "log"}})
        self.assertEqual([p["f"] for p in log_grid], [10.0, 100.0, 1000.0])

    def test_extract_inverter_metrics_symmetric_vtc(self) -> None:
        vdd = 1.8
        vin = [i * 0.01 for i in range(181)]
        # Smooth tanh-like inverter transfer centered at V_M = 0.9 V with gain ~ 18
        vout = [vdd * 0.5 * (1.0 - math.tanh(20.0 * (x - 0.9))) for x in vin]
        metrics = extract_inverter_metrics(vin, vout, vdd=vdd, target_v_m=0.9)

        self.assertAlmostEqual(metrics.v_m, 0.9, places=3)
        self.assertAlmostEqual(metrics.target_v_m_error or 0.0, 0.0, places=3)
        self.assertIsNotNone(metrics.v_il)
        self.assertIsNotNone(metrics.v_ih)
        assert metrics.v_il is not None and metrics.v_ih is not None
        self.assertLess(metrics.v_il, metrics.v_m)
        self.assertGreater(metrics.v_ih, metrics.v_m)
        self.assertGreater(metrics.nm_l or 0.0, 0.5)
        self.assertGreater(metrics.nm_h or 0.0, 0.5)
        self.assertGreater(metrics.max_dc_gain, 15.0)

    def test_extract_ac_metrics_single_pole(self) -> None:
        # H(f) = 10 / (1 + j * f / 1e6) -> DC gain = 20 dB, f_-3dB = 1 MHz, f_T ~ 9.95 MHz
        fc = 1e6
        a0 = 10.0
        freqs = [10 ** (2 + 0.1 * i) for i in range(71)]  # 100 Hz to 1 GHz
        vout = [a0 / complex(1.0, f / fc) for f in freqs]

        metrics = extract_ac_metrics(freqs, vout)
        self.assertAlmostEqual(metrics.dc_gain_linear, 10.0, places=3)
        self.assertAlmostEqual(metrics.dc_gain_db, 20.0, places=2)
        self.assertIsNotNone(metrics.f_3db_hz)
        assert metrics.f_3db_hz is not None
        self.assertAlmostEqual(metrics.f_3db_hz / fc, 1.0, delta=0.05)
        self.assertIsNotNone(metrics.unity_gain_freq_hz)
        assert metrics.unity_gain_freq_hz is not None
        expected_ft = fc * math.sqrt(a0**2 - 1.0)
        self.assertAlmostEqual(metrics.unity_gain_freq_hz / expected_ft, 1.0, delta=0.05)
        self.assertIsNotNone(metrics.phase_margin_deg)
        assert metrics.phase_margin_deg is not None
        self.assertGreater(metrics.phase_margin_deg, 85.0)

    def test_extract_ac_metrics_inverting_two_pole_phase_margin(self) -> None:
        # H(f) = -100 / ((1 + jf/1e6)(1 + jf/1e8)): PM must lie in (0, 90], not ~270.
        freqs = [10 ** (2 + 0.05 * i) for i in range(181)]
        vout = [-100.0 / (complex(1.0, f / 1e6) * complex(1.0, f / 1e8)) for f in freqs]
        metrics = extract_ac_metrics(freqs, vout)
        self.assertTrue(metrics.inverting)
        assert metrics.phase_margin_deg is not None and metrics.unity_gain_freq_hz is not None
        # Analytic: f_T ~ 78.6 MHz, PM = 180 - atan(fT/1e6) - atan(fT/1e8) ~ 52 deg.
        self.assertAlmostEqual(metrics.unity_gain_freq_hz / 78.6e6, 1.0, delta=0.03)
        self.assertAlmostEqual(metrics.phase_margin_deg, 52.0, delta=1.5)
        non_inv = extract_ac_metrics(freqs, [-v for v in vout])
        self.assertFalse(non_inv.inverting)
        self.assertAlmostEqual(non_inv.phase_margin_deg, metrics.phase_margin_deg, places=6)

    def test_extract_param_values(self) -> None:
        values = extract_param_values(
            ".param a=2u b={a*2} c = 2*ln\n+ d=10kohm f(x)={x}\n"
            ".subckt s 1 2\n.param z=5\n.ends\n.param VDD=1.8\n"
        )
        self.assertEqual(values, {"a": 2e-6, "d": 10e3, "vdd": 1.8})

    def test_extract_mirror_metrics(self) -> None:
        # Ideal-ish mirror with lambda = 0.05 V^-1 and saturation knee around 0.25 V
        vout = [i * 0.02 for i in range(91)]
        i_ref = 20e-6
        iout = []
        for v in vout:
            if v < 0.25:
                i_val = 20e-6 * (v / 0.25) * (2.0 - v / 0.25)
            else:
                i_val = 20e-6 * (1.0 + 0.02 * (v - 0.9))
            iout.append(i_val)

        metrics = extract_mirror_metrics(
            vout,
            iout,
            i_ref=i_ref,
            expected_ratio=1.0,
            nominal_vout=0.9,
            compliance_tolerance_pct=5.0,
        )
        self.assertAlmostEqual(metrics.i_out_nominal, 20e-6, places=9)
        self.assertAlmostEqual(metrics.ratio_error_pct, 0.0, places=2)
        self.assertIsNotNone(metrics.v_out_min_compliance)
        assert metrics.v_out_min_compliance is not None
        self.assertLess(metrics.v_out_min_compliance, 0.25)
        self.assertIsNotNone(metrics.output_resistance_ohm)
        assert metrics.output_resistance_ohm is not None
        self.assertAlmostEqual(metrics.output_resistance_ohm, 1.0 / (20e-6 * 0.02), delta=1e5)


if __name__ == "__main__":
    unittest.main()

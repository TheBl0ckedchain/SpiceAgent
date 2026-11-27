"""Tests for SPICE netlist parameter injection, sweep grids, and metrics extraction."""

from __future__ import annotations

import math
import unittest

from spiceagent.metrics import (
    extract_ac_metrics,
    extract_inverter_metrics,
    extract_mirror_metrics,
)
from spiceagent.netlist import (
    expand_sweep_grid,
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

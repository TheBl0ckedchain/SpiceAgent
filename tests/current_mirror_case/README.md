# Current-mirror case study (regression fixture)

An NMOS current-mirror width-ratio sweep (N = W2/W1 = 1 to 4) that a separate Claude Code session ran through the SpiceAgent MCP server on 2026-11-27.

| File | Purpose |
|---|---|
| `current_mirror_report.md` | The session's original report: hand analysis compared with simulation |
| `mirror_ratio.cir` | Testbench netlist it swept |
| `readraw.py` | Its own `.raw` reader, written because the server could not yet return values at V_out = 0.9 V |

`tests/test_live_ngspice.py::test_current_mirror_case_fixture_matches_report` reproduces the report's results table using only the server. It uses `analysis: "current_mirror"` with `iout_var`, `iref_var`, `expected_ratio_param: "n"`, `nominal_vout: 0.9` and `sample_at`. The test also runs `readraw.py` on the same run folder as an independent check of the server's parser.

## Corrections to the report

The report is kept unchanged. Two points need correcting:

- **P4 (compliance).** The report predicted V_out,min ≈ V_ov ≈ 0.232 V and treated the 0.25 V it simulated as confirmation. Those are two different quantities. V_ov is where M2 leaves saturation. The 95%-current point sits lower, because at V_DS = V_ov the current is still about 97% of its 0.9 V value. Solving the Level-1 triode equation gives about 0.20 V, and SpiceAgent's interpolated result is 0.204 V at 50 mV steps (0.201 V at 2 mV). The 0.25 V figure was simply the first 50 mV grid point above 0.95 × I_out. The conclusion that compliance does not depend on N still holds.
- **The "inferred" 0.75·VDD default.** This is now documented. The `current_mirror` analysis evaluates at 75% of the swept V_out range for NMOS (25% for PMOS) unless `nominal_vout` is given, and reports the value it used as `v_out_nominal`.

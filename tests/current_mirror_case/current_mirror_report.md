# NMOS Current Mirror: Width-Ratio Sweep (N = 1 to 4)

**Date:** 2026-11-27
**Simulator:** ngspice-47 (`/usr/bin/ngspice`), driven through the `spiceagent` MCP server
**Files in this folder:**

| File | Purpose |
|---|---|
| `current_mirror_report.md` | This report |
| `mirror_ratio.cir` | Testbench netlist used for the sweep |
| `readraw.py` | Script that reads the ngspice binary `.raw` files and extracts the values at V_out = 0.9 V |

---

## 1. Objective

1. Propose a simple NMOS current mirror.
2. Predict by hand how the currents in both branches change as the output-to-reference width ratio N = W2/W1 is swept from 1 to 4 in steps of 0.25.
3. Build the circuit in ngspice with the default devices available on the MCP server and run the sweep.
4. Compare the simulated results with the hand calculations.

---

## 2. Circuit Description

```
        VDD = 1.8 V                    Vout = 0.9 V (forced)
          │                               │
        Iref = 20 µA                    [Vm2]  ← output-branch ammeter
          │                               │
        [Vm1]  ← reference ammeter        │
          │                               │
          ├──────┬─────── gate ───────────┤
          │      │                        │
        D │   G  │                      D │
         M1 ─────┴──────────────────── M2
        S │  W1 = 2 µm                  S │  W2 = N·W1
          │  L  = 0.5 µm                  │  L  = 0.5 µm
         GND                             GND
```

| Element | Value | Role |
|---|---|---|
| VDD | 1.8 V | Supply for the reference current source |
| Iref | 20 µA (ideal DC current source) | Sets the reference-branch current |
| M1 | W = 2 µm, L = 0.5 µm (W/L = 4), diode-connected | Reference device; converts Iref into V_GS |
| M2 | W = N · 2 µm, L = 0.5 µm | Output device; copies the current, scaled by N |
| Vout | 0.9 V (VDD/2) nominal, swept 0 to 1.8 V | Forces the output drain voltage |
| Vm1, Vm2 | 0 V sources | Ammeters for the reference and output branches |

Both sources are grounded and both bodies are tied to ground, so V_SB = 0 and the body effect does not apply.

### Device model

These are the server's default generic Level-1 models ("180 nm-class"). I copied them from the netlist that the built-in `analyze_current_mirror` tool generates:

```spice
.model nch nmos level=1 vto=0.45 kp=180u gamma=0.4 phi=0.7 lambda=0.05
.model pch pmos level=1 vto=-0.45 kp=75u gamma=0.4 phi=0.7 lambda=0.05
```

| Parameter | Value |
|---|---|
| Vto | 0.45 V |
| KP (µn·Cox) | 180 µA/V² |
| λ | 0.05 V⁻¹ |
| γ | 0.4 V^½ (not active here, V_SB = 0) |
| φ | 0.7 V |

L = 0.5 µm and Iref = 20 µA match the defaults of the server's built-in mirror check.

---

## 3. Hand Calculations (Prediction)

Saturation current (Level-1 square law):

$$I_D = \frac{K_P}{2}\frac{W}{L}(V_{GS}-V_t)^2(1+\lambda V_{DS})$$

### 3.1 Gate voltage set by M1

M1 is diode-connected (V_DS = V_GS) with W/L = 4:

$$20\,\mu A = 90\,\mu \cdot 4 \cdot V_{ov}^2\,\big(1 + 0.05(0.45 + V_{ov})\big)$$

$$V_{ov}^2(1.0225 + 0.05V_{ov}) = 0.05556$$

Solving numerically gives **V_ov ≈ 0.232 V**, so **V_GS ≈ 0.682 V**.

### 3.2 Output current

M1 and M2 have the same V_GS and the same L, so the (V_GS − Vt)² terms cancel:

$$I_{out} = N\cdot I_{ref}\cdot\frac{1+\lambda V_{out}}{1+\lambda V_{GS}} = N\cdot 20\,\mu A\cdot\frac{1.045}{1.0341} = N \times 20.211\,\mu A$$

### 3.3 Predictions

| # | Prediction |
|---|---|
| P1 | The reference-branch current stays at 20 µA for every N, because the ideal source forces it and the gates draw no current. |
| P2 | I_out grows linearly with N, from 20.21 µA at N = 1 to 80.84 µA at N = 4. |
| P3 | The ratio error is a constant +1.06% for every N. It comes from the V_DS mismatch (0.9 V on M2 against 0.682 V on M1), not from the width ratio. |
| P4 | Compliance: M2 stays saturated down to V_out ≈ V_ov ≈ 0.23 V, and this does not depend on N because V_GS does not change. |
| P5 | Output resistance: r_o = (1 + λV_out)/(λ·I_out) = 20.9 V / I_out. That is 1.034 MΩ at N = 1, falling as 1/N to 0.259 MΩ at N = 4. |
| P6 | At V_out = 1.8 V and N = 1: I_out = 20 µA × 1.09/1.0341 = 21.081 µA. |

---

## 4. Simulation Setup

### 4.1 Netlist (`mirror_ratio.cir`)

```spice
* NMOS current mirror - ratio sweep N = W2/W1
.param n=1 w1=2u l=0.5u iref=20u vdd=1.8 vo=0.9
.model nch nmos level=1 vto=0.45 kp=180u gamma=0.4 phi=0.7 lambda=0.05
Vdd   vdd  0 {vdd}
Iref  vdd  nref_m {iref}
Vm1   nref_m nref 0          ; ammeter, reference branch
M1    nref nref 0 0 nch w={w1}   l={l}
Vout  out  0 {vo}
Vm2   out  out_m 0           ; ammeter, output branch
M2    out_m nref 0 0 nch w={n*w1} l={l}
.dc Vout 0 1.8 0.05
.save v(nref) i(Vm1) i(Vm2)
.end
```

Each sweep point runs a DC sweep of V_out from 0 to 1.8 V in 50 mV steps (37 points). That gives the nominal current at 0.9 V, the compliance voltage and r_o from a single run.

### 4.2 Sweep

- Parameter: `n`, `{start: 1, stop: 4, step: 0.25}`, giving 13 points
- Analysis mode: `raw_summary`
- Result: all 13 points succeeded, with no convergence errors

### 4.3 Post-processing

`raw_summary` only returns min, max, first and last for each trace, so the values at V_out = 0.9 V came from reading each point's binary `.raw` file with `readraw.py`:

- I_out and I_ref at the 0.9 V sample
- Compliance: the first V_out at which I_out reaches 95% of its 0.9 V value
- r_o: a central difference ΔV_out/ΔI_out around 0.9 V

Run it with:

```bash
python3 -I readraw.py /home/mrins/.spiceagent_runs/sweep_69b1439a
```

---

## 5. MCP Endpoints Used

| Endpoint | Call | Purpose and outcome |
|---|---|---|
| `check_ngspice` | no args | Confirmed that ngspice-47 is installed at `/usr/bin/ngspice` |
| `analyze_current_mirror` | defaults (NMOS, Iref = 20 µA, W = 2 µm, L = 500 nm, VDD = 1.8 V) | Used to find the server's default model card (from the generated netlist in `~/.spiceagent_runs/mirror_97ee6073/`) and as a baseline. Reported ratio error 3.23%, V_out,min = 0.283 V, r_o = 1.034 MΩ |
| `run_parameter_sweep` | `netlist_path` pointing to the scratchpad | **Rejected**: the path is outside the server workspace (`/home/mrins`) |
| `run_parameter_sweep` | inline `netlist`, `parameters = {n: {start:1, stop:4, step:0.25}}`, `analysis = raw_summary` | The main 13-point sweep. Raw files are in `~/.spiceagent_runs/sweep_69b1439a/point_00XX/` |

Not used: `run_spice_netlist`, `analyze_cmos_inverter`, `parse_raw_file`. The raw files were read with a local script instead, so all 13 could be processed in one pass.

---

## 6. Results (V_out = 0.9 V)

| N | I_ref sim (µA) | I_out sim (µA) | I_out pred (µA) | Error vs pred | Actual ratio I_out/I_ref | Ideal ratio error | r_o sim (MΩ) | r_o pred (MΩ) |
|---|---|---|---|---|---|---|---|---|
| 1.00 | 20.000 | 20.2110 | 20.2110 | 0.000% | 1.0106 | +1.06% | 1.034 | 1.034 |
| 1.25 | 20.000 | 25.2638 | 25.2638 | 0.000% | 1.2632 | +1.06% | 0.827 | 0.827 |
| 1.50 | 20.000 | 30.3165 | 30.3165 | 0.000% | 1.5158 | +1.06% | 0.689 | 0.689 |
| 1.75 | 20.000 | 35.3693 | 35.3693 | 0.000% | 1.7685 | +1.06% | 0.591 | 0.591 |
| 2.00 | 20.000 | 40.4220 | 40.4220 | 0.000% | 2.0211 | +1.06% | 0.517 | 0.517 |
| 2.25 | 20.000 | 45.4748 | 45.4748 | 0.000% | 2.2737 | +1.06% | 0.460 | 0.460 |
| 2.50 | 20.000 | 50.5276 | 50.5276 | 0.000% | 2.5264 | +1.06% | 0.414 | 0.414 |
| 2.75 | 20.000 | 55.5803 | 55.5803 | 0.000% | 2.7790 | +1.06% | 0.376 | 0.376 |
| 3.00 | 20.000 | 60.6331 | 60.6331 | 0.000% | 3.0317 | +1.06% | 0.345 | 0.345 |
| 3.25 | 20.000 | 65.6858 | 65.6858 | 0.000% | 3.2843 | +1.06% | 0.318 | 0.318 |
| 3.50 | 20.000 | 70.7386 | 70.7386 | 0.000% | 3.5369 | +1.06% | 0.295 | 0.295 |
| 3.75 | 20.000 | 75.7913 | 75.7913 | 0.000% | 3.7896 | +1.06% | 0.276 | 0.276 |
| 4.00 | 20.000 | 80.8441 | 80.8441 | 0.000% | 4.0422 | +1.06% | 0.259 | 0.259 |

### Other measured quantities

| Quantity | Predicted | Simulated |
|---|---|---|
| V_GS (M1) | 0.682 V | 0.68178 V (identical for all N) |
| Compliance V_out,min (95% criterion) | ≈ 0.232 V | 0.25 V for all N (first 50 mV sweep point above 0.232 V) |
| I_out at V_out = 1.8 V, N = 1 | 21.081 µA | 21.0814 µA |
| I_out at V_out = 1.8 V, N = 4 | 84.325 µA | 84.3254 µA |

### Prediction checklist

| # | Prediction | Result |
|---|---|---|
| P1 | I_ref = 20 µA, independent of N | Confirmed (20.000 µA at all points, all V_out) |
| P2 | I_out = N × 20.211 µA | Confirmed to at least 4 decimal places |
| P3 | Constant +1.06% ratio error | Confirmed |
| P4 | Compliance ≈ 0.23 V, independent of N | Confirmed within the 50 mV sweep resolution |
| P5 | r_o = 20.9 V / I_out | Confirmed |
| P6 | 21.081 µA at 1.8 V | Confirmed |

---

## 7. Discussion and Findings

1. **The match is exact because the model is the same equation.** Level-1 is the square law with channel-length modulation, which is exactly what the hand calculation uses. The agreement validates the testbench and the analysis, not real-device behaviour. With a BSIM model (e.g. SKY130 or a foundry 180 nm card), expect errors of a few percent that vary with N, caused by short-channel effects, V_DS-dependent output conductance and, in silicon, Vt and KP mismatch.

2. **The systematic error comes only from the V_DS mismatch.** The +1.06% offset is (1 + λV_out)/(1 + λV_GS) − 1 and does not depend on N. Ways to remove it:
   - bias the output at V_out = V_GS ≈ 0.682 V,
   - use a cascode or wide-swing cascode mirror, which equalises the V_DS of M1 and M2 and raises r_o by about g_m·r_o,
   - add a feedback (regulated-cascode) loop.

3. **Ratio against output impedance.** r_o scales as 1/N because r_o ≈ 1/(λ·I_D). Scaling the current up with width alone therefore costs output impedance. At N = 4 the mirror still gives about 260 kΩ, but a longer L, a cascode, or both, would be needed for a high-impedance current source.

4. **Compliance does not depend on N.** Widening M2 does not change V_GS (M1 sets it), so the minimum output voltage stays at V_ov ≈ 0.23 V across the whole sweep.

5. **Why the built-in check reported 3.23%.** The default `analyze_current_mirror` call reported a 3.23% ratio error, against 1.06% here. Working backwards, (1 + 0.05·V_out)/1.0341 = 1.0323 gives V_out ≈ 1.35 V (0.75·VDD). So that tool's default `nominal_vout` appears to be 0.75·VDD. This is inferred from the numbers and was not confirmed in the server's documentation.

### Notes on using the MCP server

- **Workspace sandbox:** the server only accepts `netlist_path` and `include_path` values under `/home/mrins`. Files elsewhere, such as the session scratchpad, are rejected unless the server is started with `--allow-outside-workspace`. Passing the netlist inline works around this.
- **`raw_summary` is coarse:** it returns only min, max, first and last for each trace. Values at a specific operating point have to come from the `.raw` files, using `parse_raw_file` or a local script.
- **Run artifacts:** every call writes its netlist, log and raw file to `~/.spiceagent_runs/<run_id>/`. This is a convenient way to see exactly what the built-in tools simulate, including their model cards.

---

## 8. Possible Next Steps

- Repeat the sweep with a realistic BSIM model (e.g. SKY130 `sky130_fd_pr__nfet_01v8`) to see the departures from the square law.
- Add a cascode stage and compare the ratio error and r_o.
- Sweep L (e.g. 0.18 to 2 µm) at a fixed N to show the trade-off between r_o and area.
- Run a Monte Carlo on Vt and KP mismatch to estimate the random ratio error.

<img src="assets/icon.svg" width="64" height="64" alt="SpiceAgent icon">

# SpiceAgent

**SpiceAgent** is a Python Model Context Protocol (MCP) server that connects **Claude Code** (and other MCP clients) to **ngspice** for automated circuit simulation, parameter sweeps, waveform parsing, and transistor sizing (`W/L` tuning).

It exposes deterministic SPICE batch execution and `.raw` binary/ASCII waveform extraction as structured MCP tools—allowing AI agents to run closed-loop DC/AC characterization and design optimization without manually parsing raw simulator logs.

---

## Features

- **Headless ngspice Execution:** Runs SPICE netlists in batch mode (`ngspice -b`) with structured exit-status, log, and error capture.
- **Parameter Sweeps:** Automates multi-point sweeps over transistor geometries (`W`, `L`), bias voltages/currents, and circuit parameters.
- **`.raw` Waveform Parsing:** Parses ngspice `.raw` simulation outputs (ASCII & IEEE-754 binary, real & complex, single & multi-plot) into structured numerical arrays.
- **Automated DC & AC Reporting:** Extracts switching thresholds ($V_M$), noise margins ($NM_L$, $NM_H$), peak DC gain, $-3\text{ dB}$ bandwidth, unity-gain frequency, phase margin, mirror ratio error, output compliance ($V_{\text{out,min}}$), and output resistance ($r_o$).
- **Built-in CMOS Testbenches:** Pre-configured verification and `W/L` tuning flows for **CMOS inverters** and **current mirrors**.

---

## Architecture Overview

SpiceAgent separates agent reasoning from deterministic numerical simulation via a stateless/workspace-scoped MCP server:

```text
┌──────────────────────┐       MCP (stdio / JSON-RPC)       ┌──────────────────────────────┐
│     Claude Code      │ ◄────────────────────────────────► │    SpiceAgent MCP Server     │
│  (Agent & Reasoning) │                                    │           (Python)           │
└──────────────────────┘                                    └──────────────┬───────────────┘
                                                                           │
                       ┌───────────────────────────────────────────────────┼───────────────────┐
                       ▼                                                   ▼                   ▼
        ┌─────────────────────────────┐                     ┌─────────────────────────────┐  ┌─────────────────────┐
        │   Netlist & Sweep Manager   │                     │    ngspice Batch Runner     │  │  .raw Parser &      │
        │ - Parameter injection (W/L) │                     │ - Subprocess execution      │  │  Metrics Extractor  │
        │ - Testbench templates       │                     │ - Timeout & log capture     │  │ - DC/AC analysis    │
        └──────────────┬──────────────┘                     └──────────────┬──────────────┘  └──────────┬──────────┘
                       │                                                   │                              │
                       └───────────────────────► .cir / .sp ───────────────┴──────────► .raw ─────────────┘
```

---

## Installation

### 1. Install `ngspice`
Ensure `ngspice` is available on your `PATH` (or set `SPICEAGENT_NGSPICE_BIN`):

- **Debian / Ubuntu:** `sudo apt install ngspice`
- **Arch Linux:** `sudo pacman -S ngspice`
- **macOS (Homebrew):** `brew install ngspice`

### 2. Install `spiceagent`
SpiceAgent's core requires only Python $\ge 3.10$ (zero external runtime dependencies):

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Or run directly from the source tree without installing:

```bash
PYTHONPATH=src python3 -m spiceagent.cli serve --workspace /path/to/circuits
```

---

## MCP Client Configuration (Claude Code)

Add SpiceAgent to your project `.mcp.json` or Claude Code configuration:

```json
{
  "mcpServers": {
    "spiceagent": {
      "command": "spiceagent",
      "args": ["serve", "--workspace", "/path/to/your/workspace"]
    }
  }
}
```

To make it available in every Claude Code session (workspace = the session's project directory):

```bash
claude mcp add spiceagent --scope user \
  -e PYTHONPATH=/path/to/spiceagent/src \
  -- python3 -m spiceagent.cli serve --allow-path /tmp
```

If running directly from a clone without installation:

```json
{
  "mcpServers": {
    "spiceagent": {
      "command": "python3",
      "args": ["-m", "spiceagent.cli", "serve", "--workspace", "/path/to/your/workspace"],
      "env": {
        "PYTHONPATH": "/path/to/spiceagent/src"
      }
    }
  }
}
```

---

## MCP Tools & Resources

### Tools
- `check_ngspice` — Verify `ngspice` executable resolution and version.
- `run_spice_netlist` — Run an inline netlist or `.cir`/`.sp` file with optional `.param` overrides; returns logs, errors/warnings, and parsed `.raw` plots. `max_points` evenly decimates each trace across its full range (first and last sample kept); responses report `returned_points` and `downsampled`. `sample_at` (e.g. `0.9`, `[0.5, 1.35]`, `"1meg"`) interpolates every trace at chosen points of the sweep/time/frequency axis; AC traces return `{mag, db, phase_deg}`.
- `parse_raw_file` — Parse any ngspice ASCII or binary `.raw` file into structured JSON arrays.
- `run_parameter_sweep` — Evaluate a Cartesian grid over `.param` values (explicit lists or `{start, stop, step|points, scale}`) with optional automated metric extraction (`raw_summary`, `inverter_dc`, `ac`, `current_mirror`). Metric context (e.g. `vdd`, `iref`, `w_ref`/`l_ref` for the expected mirror ratio) comes from swept/base parameters first, then `metric_config`, then numeric `.param` defaults found in the netlist. Every `metric_config` key is documented in the tool schema; the most useful:

  | Analysis | Keys |
  |---|---|
  | all | `sample_at`, `sample_var` — trace values at chosen x points (no custom `.raw` scripts needed) |
  | `inverter_dc` | `vin_var`, `vout_var`, `vdd`, `target_v_m` |
  | `ac` | `freq_var`, `vout_var`, `vin_var` (gain = vout/vin) |
  | `current_mirror` | `vout_var`, `iout_var` (e.g. `i(vm2)`), `iref_var` (measure I_ref from a trace), `i_ref`, `expected_ratio` or `expected_ratio_param` (e.g. `"n"` for a swept ratio), `nominal_vout` (default 75% of the V_out sweep for NMOS / 25% for PMOS), `compliance_tolerance_pct`, `polarity` |

  Mirror results state where values came from (`expected_ratio_source`, `i_ref_source`, `v_out_nominal`) and carry a `warning` if the expected ratio silently defaulted to 1. `best_point_criterion` explains how `best_point` was chosen (`null` for `raw_summary`, which has no objective). An unknown `analysis` or an explicitly named trace that does not exist is reported as an error rather than guessed.

  Worked example: [`tests/current_mirror_case/`](tests/current_mirror_case/) (an N = 1…4 mirror ratio sweep reproduced entirely through this tool).
- `analyze_cmos_inverter` — Characterize or sweep `W/L` (or `vdd`) on a CMOS inverter to extract $V_M$, $V_{IL}$, $V_{IH}$, $NM_L$, $NM_H$, peak DC gain, and optional small-signal AC $-3\text{ dB}$ bandwidth / unity-gain frequency / phase margin. Without an explicit `target_v_m`, each point targets its own $V_{DD}/2$. Phase margin is measured on $-H(f)$ for inverting responses (flagged `inverting: true`).
- `analyze_current_mirror` — Characterize or sweep `W/L` on an NMOS or PMOS current mirror to extract mirror ratio error, output compliance $V_{\text{out,min}}$, and output resistance $r_o$.

### Netlist handling
- Every run is executed on a copy inside an isolated run directory (`<workspace>/.spiceagent_runs/<run>/`). Relative `.include` / `.inc` / `.lib <file> <section>` paths are rewritten to absolute paths against the original netlist's folder (or the workspace for inline netlists). Other relative file references (e.g. `PWL file=`, `.control` `source`) are not rewritten — use absolute paths for those.
- `.param` overrides understand spaces around `=`, `{...}` / quoted expressions, function definitions (left untouched), and `+` continuation lines.
- The built-in testbenches sweep their input/output from `0` to `{vdd}`, so supply sweeps characterize the full transfer curve.

### Workspace safety
- Tool-supplied paths (`netlist_path`, `raw_path`, `include_path`) must resolve inside the workspace or a directory added with `--allow-path DIR` (repeatable, e.g. `--allow-path /tmp` for agent scratchpads, `--allow-path /opt/pdk`). `--allow-outside-workspace` lifts the restriction entirely. Paths referenced *inside* a netlist are not restricted.
- When registered at user scope without `--workspace`, the workspace is the directory Claude Code was started in.
- Only the newest 100 run directories are kept; tune with `--max-runs N` (`0` disables pruning).

### Protocol
- MCP over stdio with newline-delimited or `Content-Length` framing; JSON-RPC batches are accepted. Negotiates protocol versions `2025-06-18`, `2025-03-26`, and `2024-11-05` (unknown requests fall back to the newest). Malformed messages yield JSON-RPC errors instead of terminating the server.

### Resources
- `spiceagent://testbenches/cmos_inverter_dc`
- `spiceagent://testbenches/cmos_inverter_ac`
- `spiceagent://testbenches/current_mirror`

---

## CLI Utilities

```bash
spiceagent check
spiceagent run circuit.cir --param wn=1u --param wp=2.8u
spiceagent parse-raw circuit.raw --summary
spiceagent serve --workspace .
spiceagent serve --workspace . --allow-path /tmp --max-runs 0
```

`spiceagent run --param ...` writes the parameterized copy as `<name>.spiceagent.cir` next to the run outputs and never overwrites the source netlist.

---

## Running Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

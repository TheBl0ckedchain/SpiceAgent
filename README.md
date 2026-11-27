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
- `run_spice_netlist` — Run an inline netlist or `.cir`/`.sp` file with optional `.param` overrides; returns logs, errors/warnings, and parsed `.raw` plots.
- `parse_raw_file` — Parse any ngspice ASCII or binary `.raw` file into structured JSON arrays.
- `run_parameter_sweep` — Evaluate a Cartesian grid over `.param` values (explicit lists or `{start, stop, step|points, scale}`) with optional automated metric extraction (`raw_summary`, `inverter_dc`, `ac`, `current_mirror`).
- `analyze_cmos_inverter` — Characterize or sweep `W/L` on a CMOS inverter to extract $V_M$, $V_{IL}$, $V_{IH}$, $NM_L$, $NM_H$, peak DC gain, and optional small-signal AC $-3\text{ dB}$ bandwidth.
- `analyze_current_mirror` — Characterize or sweep `W/L` on an NMOS or PMOS current mirror to extract mirror ratio error, output compliance $V_{\text{out,min}}$, and output resistance $r_o$.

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
```

---

## Running Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

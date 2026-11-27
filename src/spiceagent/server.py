"""MCP stdio JSON-RPC 2.0 server exposing SpiceAgent simulation & sizing tools."""

from __future__ import annotations

import json
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any, BinaryIO, Callable

from spiceagent import __version__
from spiceagent.raw_parser import parse_raw_file
from spiceagent.response import DEFAULT_MAX_RESPONSE_CHARS, fit_sweep_payload, json_size
from spiceagent.safety import NetlistScan, scan_netlist
from spiceagent.runner import check_ngspice, run_netlist
from spiceagent.sweeps import (
    analyze_cmos_inverter,
    analyze_current_mirror,
    run_parameter_sweep,
    sample_plot,
)
from spiceagent.testbenches import (
    build_current_mirror_netlist,
    build_inverter_ac_netlist,
    build_inverter_dc_netlist,
)

MCP_PROTOCOL_VERSION = "2024-11-05"
# Newest first; the first entry is offered when the client asks for an unknown version.
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
RUNS_DIRNAME = ".spiceagent_runs"
DEFAULT_MAX_RUNS = 100


class JsonRpcError(Exception):
    """Protocol-level JSON-RPC error (reported in the response's `error` member)."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ToolExecutionError(Exception):
    """Raised when a tool call fails with invalid parameters or missing inputs."""


_SAMPLE_AT_SCHEMA: dict[str, Any] = {
    "description": (
        "Value(s) of the plot's scale variable (DC sweep voltage, time, or frequency) at which every "
        "trace is linearly interpolated, e.g. 0.9 or [0.5, 0.9, 1.35] or '1meg'. Out-of-range points "
        "return null. Complex (AC) traces return {mag, db, phase_deg}."
    ),
    "anyOf": [
        {"type": ["number", "string"]},
        {"type": "array", "items": {"type": ["number", "string"]}},
    ],
}

_SAMPLE_VAR_SCHEMA: dict[str, Any] = {
    "type": "string",
    "description": "Scale variable to sample against (defaults to the plot's first variable).",
}

_OBJECTIVE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Custom best-point selection, overriding the analysis default: {metric, goal: max|min|target, "
        "target?}. Example: {'metric': 'unity_gain_freq_hz', 'goal': 'max'} or "
        "{'metric': 'v_m', 'goal': 'target', 'target': 0.9}. Required for a non-null best_point with "
        "analysis 'ac' or 'raw_summary'."
    ),
    "properties": {
        "metric": {"type": "string"},
        "goal": {"type": "string", "enum": ["max", "min", "target"]},
        "target": {"type": "number"},
    },
    "required": ["metric", "goal"],
}

_METRIC_CONFIG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Options for the chosen analysis. Values for vdd / iref and W/L are looked up with precedence: "
        "swept or base parameters > metric_config > numeric .param defaults in the netlist. "
        "Trace names are matched case-insensitively, e.g. 'v(out)', 'i(vm2)'."
    ),
    "properties": {
        "sample_at": _SAMPLE_AT_SCHEMA,
        "sample_var": _SAMPLE_VAR_SCHEMA,
        "vin_var": {
            "type": "string",
            "description": "inverter_dc: input trace (default v(in) / v-sweep). ac: optional input trace; gain = vout/vin.",
        },
        "vout_var": {
            "type": "string",
            "description": "Output trace. inverter_dc/ac default v(out); current_mirror: the swept output voltage (default v(out) / v-sweep).",
        },
        "freq_var": {"type": "string", "description": "ac: frequency trace (default 'frequency')."},
        "vdd": {"type": "number", "description": "inverter_dc: supply used for V_M target (vdd/2) when no 'vdd' parameter exists."},
        "target_v_m": {"type": "number", "description": "inverter_dc: switching-threshold target; best point minimizes |V_M - target| (default vdd/2)."},
        "iout_var": {
            "type": "string",
            "description": "current_mirror: output-branch current trace, e.g. 'i(vm2)' (default i(vmeas)). Sign is normalized to positive.",
        },
        "iref_var": {
            "type": "string",
            "description": "current_mirror: measure I_ref from this trace (e.g. 'i(vm1)') at the nominal V_out instead of using a parameter.",
        },
        "i_ref": {"type": ["number", "string"], "description": "current_mirror: reference current if no 'iref'/'i_ref' parameter exists (default 20u)."},
        "expected_ratio": {"type": "number", "description": "current_mirror: fixed expected I_out/I_ref for every point."},
        "expected_ratio_param": {
            "type": "string",
            "description": (
                "current_mirror: name of a (swept) parameter holding the expected ratio per point, e.g. 'n'. "
                "Without this or expected_ratio, the ratio is (w_out/l_out)/(w_ref/l_ref) when those params exist, else 1.0 "
                "(flagged with a warning)."
            ),
        },
        "nominal_vout": {
            "type": "number",
            "description": (
                "current_mirror: V_out at which current, ratio and r_o are evaluated. Default: 75% of the "
                "swept V_out range for NMOS, 25% for PMOS (reported back as v_out_nominal)."
            ),
        },
        "compliance_tolerance_pct": {
            "type": "number",
            "default": 5.0,
            "description": "current_mirror: compliance = V_out where I_out deviates from its nominal value by this percentage.",
        },
        "polarity": {"type": "string", "enum": ["nmos", "pmos"], "default": "nmos", "description": "current_mirror polarity."},
        "objective": _OBJECTIVE_SCHEMA,
    },
    "additionalProperties": True,
}


_DETAIL_SCHEMA: dict[str, Any] = {
    "type": "string",
    "enum": ["auto", "full", "compact"],
    "default": "auto",
    "description": (
        "Response size. auto: full per-point data if it fits the response budget, otherwise compact "
        "and, if still too big, an evenly spaced subset of points (points_truncated). compact: rounded "
        "metrics, no raw paths. full: never compacted. The complete result is always written to "
        "full_result_path."
    ),
}

_FIELDS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Only return these per-point metric fields, e.g. ['v_m', 'max_dc_gain'].",
}

_METRIC_DEFINITIONS = (
    "Metric definitions: V_M is where Vout = Vin; V_IL / V_IH are the unity-gain (dVout/dVin = -1) "
    "points; NM_L = V_IL - V_OL and NM_H = V_OH - V_IH, with V_OL / V_OH the output at V_IH / V_IL. "
    "max_dc_gain is the peak |dVout/dVin|, refined with a fine sweep around V_M (max_dc_gain_resolved "
    "tells whether the peak is resolved). AC: f_3db_hz is where |H| falls 3.0103 dB (1/sqrt(2)) below "
    "the low-frequency gain; unity_gain_freq_hz is where |H| = 1; phase margin is 180 deg + phase at "
    "unity gain, measured on -H for inverting stages (inverting=true), so a single-pole inverter "
    "reports about 90 deg. Current mirror: compliance v_out_min (NMOS) / v_out_max (PMOS) is where "
    "I_out deviates from the nominal value by compliance_tolerance_pct; the other bound is null."
)

_TESTBENCH_NOTE = (
    "Built-in models nch / pch are Level-1 (VTO 0.45 / -0.45 V, KP 180u / 75u, lambda 0.05) unless model_card or include_path "
    "is given. The generated netlist is written to testbench_netlist so it can be reused with "
    "run_spice_netlist / run_parameter_sweep."
)


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "check_ngspice",
            "description": "Check whether ngspice is installed and return its executable path and version.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "ngspice_bin": {
                        "type": "string",
                        "description": "Optional override path to the ngspice executable.",
                    }
                },
            },
        },
        {
            "name": "run_spice_netlist",
            "description": (
                "Execute a SPICE netlist in headless batch mode (ngspice -b), returning "
                "exit status, parsed errors/warnings, and extracted .raw waveform plots. "
                "Ignored or unrecognized netlist lines are reported as errors (success=false). "
                "Unknown names in 'parameters' are rejected. .include/.lib and file= references must "
                "stay inside the allowed directories, and .control blocks are refused unless the server "
                "runs with --allow-control. Large waveforms are decimated automatically to fit the "
                "response budget (auto_downsampled)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "netlist": {
                        "type": "string",
                        "description": "Inline SPICE netlist content (mutually exclusive with netlist_path).",
                    },
                    "netlist_path": {
                        "type": "string",
                        "description": "Path to a .cir / .sp netlist file.",
                    },
                    "parameters": {
                        "type": "object",
                        "description": "Optional .param overrides, e.g. {'wn': '1u', 'wp': '2.5u'}.",
                        "additionalProperties": {"type": ["number", "string"]},
                    },
                    "include_data": {
                        "type": "boolean",
                        "default": True,
                        "description": "Whether to include numerical trace arrays in the response.",
                    },
                    "max_points": {
                        "type": "integer",
                        "description": (
                            "Optional cap on waveform samples returned per trace; samples are "
                            "evenly decimated across the full trace (first and last kept)."
                        ),
                    },
                    "sample_at": _SAMPLE_AT_SCHEMA,
                    "sample_var": _SAMPLE_VAR_SCHEMA,
                    "include_log": {
                        "type": ["boolean", "string"],
                        "default": "auto",
                        "description": "Include the full ngspice log: 'auto' (only when the run failed), true, or false.",
                    },
                    "timeout": {
                        "type": "number",
                        "default": 30.0,
                        "description": "Subprocess timeout in seconds.",
                    },
                },
            },
        },
        {
            "name": "parse_raw_file",
            "description": "Parse an ngspice ASCII or binary .raw file into structured plot metadata and numerical arrays.",
            "inputSchema": {
                "type": "object",
                "required": ["raw_path"],
                "properties": {
                    "raw_path": {
                        "type": "string",
                        "description": "Path to the ngspice .raw file.",
                    },
                    "include_data": {
                        "type": "boolean",
                        "default": True,
                    },
                    "max_points": {
                        "type": "integer",
                        "description": "Optional cap on samples per trace (evenly decimated across the trace).",
                    },
                },
            },
        },
        {
            "name": "run_parameter_sweep",
            "description": (
                "Run a multi-point parameter sweep over transistor geometries (W, L), bias sources, "
                "or circuit parameters and extract DC/AC/mirror metrics across all runs. Each point "
                "reports its metrics and raw_path. best_point/best_point_criterion summarize the "
                "optimum: inverter_dc minimizes |V_M - target|, current_mirror maximizes compliance "
                "headroom then minimizes ratio error; ac and raw_summary need metric_config.objective "
                "(else null). Sweep names must exist in the netlist (as .param or {expr} references). "
                "A metric_config mistake (unknown trace or parameter) aborts at the first point. "
                + _METRIC_DEFINITIONS
            ),
            "inputSchema": {
                "type": "object",
                "required": ["parameters"],
                "properties": {
                    "netlist": {"type": "string", "description": "Inline SPICE netlist."},
                    "netlist_path": {"type": "string", "description": "Path to SPICE netlist file."},
                    "parameters": {
                        "type": "object",
                        "description": (
                            "Sweep grid mapping parameter names to value lists or range dicts "
                            "{start, stop, step|points, scale?}."
                        ),
                    },
                    "base_parameters": {
                        "type": "object",
                        "description": "Fixed .param overrides applied to every sweep point.",
                    },
                    "analysis": {
                        "type": "string",
                        "enum": ["raw_summary", "inverter_dc", "ac", "current_mirror"],
                        "default": "raw_summary",
                        "description": (
                            "Per-point metric extraction. raw_summary: min/max/first/last per trace "
                            "(plus values at sample_at). inverter_dc: V_M, V_IL, V_IH, NM_L, NM_H, max gain. "
                            "ac: DC gain, peak gain, f_-3dB, unity-gain freq, phase margin. current_mirror: "
                            "ratio error, V_out,min / V_out,max compliance, r_o at the nominal V_out."
                        ),
                    },
                    "metric_config": _METRIC_CONFIG_SCHEMA,
                    "detail": _DETAIL_SCHEMA,
                    "fields": _FIELDS_SCHEMA,
                    "timeout": {"type": "number", "default": 30.0},
                },
            },
        },
        {
            "name": "analyze_cmos_inverter",
            "description": (
                "Run built-in CMOS inverter DC VTC characterization (V_M, V_IL, V_IH, NM_L, NM_H, max DC gain) "
                "and optional W/L sweep or small-signal AC (-3 dB bandwidth) extraction. Topology: Mp (out, in, "
                "vdd, vdd) and Mn (out, in, 0, 0), Cload from out to 0, Vin swept 0..vdd in dc_step; the AC "
                "testbench biases Vin at V_M. Returns dc_sweep (and ac_sweep) in the run_parameter_sweep format. "
                + _TESTBENCH_NOTE + " " + _METRIC_DEFINITIONS
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "wn": {"type": ["number", "string"], "default": "1u"},
                    "wp": {"type": ["number", "string"], "default": "2.4u"},
                    "ln": {"type": ["number", "string"], "default": "180n"},
                    "lp": {"type": ["number", "string"], "default": "180n"},
                    "vdd": {"type": "number", "default": 1.8},
                    "cload": {"type": ["number", "string"], "default": "10f"},
                    "dc_step": {"type": "number", "default": 0.01},
                    "sweep": {
                        "type": "object",
                        "description": (
                            "Optional sweep grid in the run_parameter_sweep format: keys wn, wp, ln, lp, vdd, cload "
                            "mapping to value lists or {start, stop, step|points, scale?}, e.g. "
                            "{'wp': {'start': '1u', 'stop': '4u', 'points': 7}}. Unswept keys keep their arguments."
                        ),
                    },
                    "target_v_m": {"type": "number", "description": "Target switching threshold (defaults to vdd/2)."},
                    "refine_gain": {
                        "type": "boolean",
                        "default": True,
                        "description": "Re-run a fine Vin sweep around V_M so max_dc_gain is not limited by dc_step.",
                    },
                    "include_ac": {"type": "boolean", "default": False},
                    "ac_stop_hz": {"type": "number", "default": 1e11},
                    "model_card": {"type": "string", "description": "Inline .model cards named nch (NMOS) / pch (PMOS)."},
                    "include_path": {"type": "string", "description": "Model file to .include (must be in an allowed directory)."},
                    "detail": _DETAIL_SCHEMA,
                    "fields": _FIELDS_SCHEMA,
                    "timeout": {"type": "number", "default": 30.0},
                },
            },
        },
        {
            "name": "analyze_current_mirror",
            "description": (
                "Run built-in NMOS or PMOS current mirror verification and W/L sweep, reporting "
                "mirror ratio error, output compliance voltage, and output resistance r_o. Topology (NMOS): "
                "Iref from vdd into diode-connected Mref; Mout drain through a 0 V ammeter Vmeas to Vout, which is "
                "swept 0..vdd in dc_step. PMOS mirrors this to vdd. Compliance is v_out_min for NMOS and "
                "v_out_max for PMOS (the other is null). " + _TESTBENCH_NOTE
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "w_ref": {"type": ["number", "string"], "default": "2u"},
                    "l_ref": {"type": ["number", "string"], "default": "500n"},
                    "w_out": {"type": ["number", "string"], "default": "2u"},
                    "l_out": {"type": ["number", "string"], "default": "500n"},
                    "iref": {"type": ["number", "string"], "default": "20u"},
                    "vdd": {"type": "number", "default": 1.8},
                    "dc_step": {"type": "number", "default": 0.01},
                    "polarity": {"type": "string", "enum": ["nmos", "pmos"], "default": "nmos"},
                    "sweep": {
                        "type": "object",
                        "description": (
                            "Optional sweep grid in the run_parameter_sweep format: keys w_ref, l_ref, w_out, l_out, "
                            "iref, vdd, e.g. {'w_out': ['2u', '4u', '8u']}."
                        ),
                    },
                    "expected_ratio": {
                        "type": "number",
                        "description": "Expected I_out/I_ref (default (w_out/l_out)/(w_ref/l_ref) per point).",
                    },
                    "nominal_vout": {
                        "type": "number",
                        "description": "V_out where ratio and r_o are evaluated (default 75%/25% of vdd for NMOS/PMOS).",
                    },
                    "compliance_tolerance_pct": {"type": "number", "default": 5.0},
                    "model_card": {"type": "string", "description": "Inline .model cards named nch (NMOS) / pch (PMOS)."},
                    "include_path": {"type": "string", "description": "Model file to .include (must be in an allowed directory)."},
                    "detail": _DETAIL_SCHEMA,
                    "fields": _FIELDS_SCHEMA,
                    "timeout": {"type": "number", "default": 30.0},
                },
            },
        },
    ]


def _resource_definitions() -> list[dict[str, Any]]:
    return [
        {
            "uri": "spiceagent://testbenches/cmos_inverter_dc",
            "name": "CMOS Inverter DC Testbench",
            "description": "Default parameterized CMOS inverter DC VTC netlist template.",
            "mimeType": "text/plain",
        },
        {
            "uri": "spiceagent://testbenches/cmos_inverter_ac",
            "name": "CMOS Inverter AC Testbench",
            "description": "Default parameterized CMOS inverter small-signal AC netlist template.",
            "mimeType": "text/plain",
        },
        {
            "uri": "spiceagent://testbenches/current_mirror",
            "name": "CMOS Current Mirror Testbench",
            "description": "Default parameterized NMOS current mirror DC compliance netlist template.",
            "mimeType": "text/plain",
        },
    ]


class SpiceAgentServer:
    """Stateless/workspace-scoped MCP JSON-RPC 2.0 server for ngspice automation."""

    def __init__(
        self,
        workspace_dir: str | Path | None = None,
        ngspice_bin: str | None = None,
        *,
        allow_outside_workspace: bool = False,
        allowed_paths: list[str | Path] | None = None,
        max_runs: int | None = DEFAULT_MAX_RUNS,
        allow_control: bool = False,
        max_response_chars: int = DEFAULT_MAX_RESPONSE_CHARS,
    ) -> None:
        self.workspace_dir = Path(workspace_dir).resolve() if workspace_dir else Path.cwd().resolve()
        self.ngspice_bin = ngspice_bin
        self.allow_outside_workspace = allow_outside_workspace
        # Extra directory trees (besides the workspace) that tool paths may point into.
        self.allowed_roots = [self.workspace_dir] + [
            Path(p).expanduser().resolve() for p in (allowed_paths or [])
        ]
        # .control blocks can run shell commands; only trusted deployments should enable them.
        self.allow_control = allow_control
        self.max_response_chars = max(2_000, int(max_response_chars))
        # None or <= 0 disables pruning of old run directories.
        self.max_runs = max_runs if (max_runs is not None and max_runs > 0) else None
        self._tool_handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "check_ngspice": self._handle_check_ngspice,
            "run_spice_netlist": self._handle_run_spice_netlist,
            "parse_raw_file": self._handle_parse_raw_file,
            "run_parameter_sweep": self._handle_run_parameter_sweep,
            "analyze_cmos_inverter": self._handle_analyze_cmos_inverter,
            "analyze_current_mirror": self._handle_analyze_current_mirror,
        }

    def _is_path_allowed(self, path: Path) -> bool:
        if self.allow_outside_workspace:
            return True
        resolved = path.resolve()
        return any(resolved.is_relative_to(root) for root in self.allowed_roots)

    def _netlist_check(self, netlist_text: str, base_dir: Path) -> NetlistScan:
        """Apply the netlist safety policy (includes, file= refs, .control) before simulating."""
        return scan_netlist(
            netlist_text,
            base_dir,
            is_path_allowed=self._is_path_allowed,
            allow_control=self.allow_control,
        )

    def _fit_simulation(self, build: Callable[[int | None], dict[str, Any]], max_points: int | None) -> dict[str, Any]:
        """Serialize waveform payloads, decimating traces automatically if over budget."""
        payload = build(max_points)
        if json_size(payload) <= self.max_response_chars:
            return payload
        for candidate in (2000, 1000, 500, 200, 100, 50, 20, 10):
            if max_points is not None and candidate >= max_points:
                continue
            payload = build(candidate)
            if json_size(payload) <= self.max_response_chars:
                break
        payload["auto_downsampled"] = (
            f"Traces were decimated to fit the {self.max_response_chars}-character response budget; "
            "pass a smaller max_points, include_data=false with sample_at, or read raw_path with parse_raw_file."
        )
        return payload

    def _resolve_path(self, raw_path: str) -> Path:
        """Resolve a tool-supplied path against the workspace, enforcing confinement."""
        candidate = Path(str(raw_path)).expanduser()
        if not candidate.is_absolute():
            candidate = self.workspace_dir / candidate
        resolved = candidate.resolve()
        if not self.allow_outside_workspace and not any(
            resolved.is_relative_to(root) for root in self.allowed_roots
        ):
            roots = ", ".join(str(r) for r in self.allowed_roots)
            raise ToolExecutionError(
                f"Path {raw_path!r} resolves outside the allowed directories ({roots}). "
                "Pass the netlist inline, or start the server with --allow-path DIR "
                "(or --allow-outside-workspace)."
            )
        return resolved

    @property
    def runs_dir(self) -> Path:
        return self.workspace_dir / RUNS_DIRNAME

    def _new_run_dir(self, prefix: str) -> Path:
        run_root = self.runs_dir / f"{prefix}_{uuid.uuid4().hex[:8]}"
        run_root.mkdir(parents=True, exist_ok=True)
        self._prune_runs(keep=run_root)
        return run_root

    def _prune_runs(self, keep: Path | None = None) -> None:
        """Delete the oldest run directories beyond `max_runs` (newest are kept)."""
        if self.max_runs is None or not self.runs_dir.is_dir():
            return
        try:
            run_dirs = sorted(
                (d for d in self.runs_dir.iterdir() if d.is_dir()),
                key=lambda d: d.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return
        for stale in run_dirs[self.max_runs :]:
            if keep is not None and stale == keep:
                continue
            shutil.rmtree(stale, ignore_errors=True)

    def _load_netlist_text(self, args: dict[str, Any]) -> tuple[str, Path]:
        """Return (netlist text, base dir for resolving relative .include/.lib paths)."""
        netlist = args.get("netlist")
        netlist_path = args.get("netlist_path")
        if netlist and netlist_path:
            raise ToolExecutionError("Provide either 'netlist' or 'netlist_path', not both.")
        if netlist:
            return str(netlist), self.workspace_dir
        if netlist_path:
            resolved = self._resolve_path(str(netlist_path))
            if not resolved.is_file():
                raise ToolExecutionError(f"Netlist file not found: {resolved}")
            return resolved.read_text(encoding="utf-8"), resolved.parent
        raise ToolExecutionError("Either 'netlist' or 'netlist_path' must be provided.")

    def _handle_check_ngspice(self, args: dict[str, Any]) -> dict[str, Any]:
        return check_ngspice(ngspice_bin=args.get("ngspice_bin") or self.ngspice_bin)

    def _handle_run_spice_netlist(self, args: dict[str, Any]) -> dict[str, Any]:
        parameters = args.get("parameters")
        include_data = bool(args.get("include_data", True))
        max_points = args.get("max_points")
        timeout = float(args.get("timeout", 30.0))
        include_log = args.get("include_log", "auto")

        if parameters is not None and not isinstance(parameters, dict):
            raise ToolExecutionError("'parameters' must be an object mapping names to values.")

        text, base_dir = self._load_netlist_text(args)
        netlist_path = args.get("netlist_path")
        filename = Path(str(netlist_path)).name if netlist_path else "circuit.cir"
        run_dir = self._new_run_dir("sim")
        # The netlist is always copied into an isolated run directory; relative
        # .include/.lib paths are rewritten against its original location.
        result = run_netlist(
            text,
            parameters=parameters,
            workdir=run_dir,
            filename=filename,
            timeout=timeout,
            ngspice_bin=self.ngspice_bin,
            include_base_dir=base_dir,
            netlist_check=self._netlist_check,
        )
        sample_at = args.get("sample_at")
        samples = (
            [sample_plot(plot, sample_at, args.get("sample_var")) if plot.n_points >= 2 else None for plot in result.plots]
            if sample_at is not None
            else None
        )
        show_log = (not result.success) if include_log in (None, "auto") else bool(include_log)

        def build(points: int | None) -> dict[str, Any]:
            payload = result.to_dict(include_data=include_data, max_points=points)
            if not show_log:
                payload.pop("log", None)
            for plot_payload, plot_samples in zip(payload["plots"], samples or []):
                if plot_samples:
                    plot_payload.update(plot_samples)
            return payload

        return self._fit_simulation(build, max_points)

    def _handle_parse_raw_file(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_path = args.get("raw_path")
        if not raw_path:
            raise ToolExecutionError("'raw_path' is required.")
        resolved = self._resolve_path(str(raw_path))
        if not resolved.is_file():
            raise ToolExecutionError(f".raw file not found: {resolved}")
        include_data = bool(args.get("include_data", True))
        max_points = args.get("max_points")
        plots = parse_raw_file(resolved)
        return self._fit_simulation(
            lambda points: {
                "raw_path": str(resolved),
                "plot_count": len(plots),
                "plots": [p.to_dict(include_data=include_data, max_points=points) for p in plots],
            },
            max_points,
        )

    def _handle_run_parameter_sweep(self, args: dict[str, Any]) -> dict[str, Any]:
        parameters = args.get("parameters")
        if not isinstance(parameters, dict) or not parameters:
            raise ToolExecutionError("'parameters' must be a non-empty dictionary.")
        text, base_dir = self._load_netlist_text(args)
        run_dir = self._new_run_dir("sweep")
        sweep_result = run_parameter_sweep(
            text,
            parameters,
            base_parameters=args.get("base_parameters"),
            analysis=str(args.get("analysis", "raw_summary")),
            metric_config=args.get("metric_config"),
            workdir=run_dir,
            timeout=float(args.get("timeout", 30.0)),
            ngspice_bin=self.ngspice_bin,
            include_base_dir=base_dir,
            netlist_check=self._netlist_check,
        )
        return self._fit_sweep(sweep_result.to_dict(), run_dir, args)

    def _fit_sweep(self, payload: dict[str, Any], run_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
        fields = args.get("fields")
        if fields is not None and (not isinstance(fields, list) or not all(isinstance(f, str) for f in fields)):
            raise ToolExecutionError("'fields' must be a list of metric names.")
        return fit_sweep_payload(
            payload,
            result_path=run_dir / "result.json",
            detail=str(args.get("detail", "auto")),
            fields=fields,
            budget=self.max_response_chars,
        )

    def _handle_analyze_cmos_inverter(self, args: dict[str, Any]) -> dict[str, Any]:
        run_dir = self._new_run_dir("inv")
        include_path = args.get("include_path")
        if include_path:
            include_path = str(self._resolve_path(str(include_path)))
        payload = analyze_cmos_inverter(
            wn=args.get("wn", "1u"),
            wp=args.get("wp", "2.4u"),
            ln=args.get("ln", "180n"),
            lp=args.get("lp", "180n"),
            vdd=float(args.get("vdd", 1.8)),
            cload=args.get("cload", "10f"),
            dc_step=float(args.get("dc_step", 0.01)),
            sweep=args.get("sweep"),
            target_v_m=args.get("target_v_m"),
            include_ac=bool(args.get("include_ac", False)),
            ac_stop_hz=float(args.get("ac_stop_hz", 1e11)),
            model_card=args.get("model_card"),
            include_path=include_path,
            workdir=run_dir,
            timeout=float(args.get("timeout", 30.0)),
            ngspice_bin=self.ngspice_bin,
            refine_gain=bool(args.get("refine_gain", True)),
            netlist_check=self._netlist_check,
        )
        return self._fit_sweep(payload, run_dir, args)

    def _handle_analyze_current_mirror(self, args: dict[str, Any]) -> dict[str, Any]:
        run_dir = self._new_run_dir("mirror")
        include_path = args.get("include_path")
        if include_path:
            include_path = str(self._resolve_path(str(include_path)))
        payload = analyze_current_mirror(
            w_ref=args.get("w_ref", "2u"),
            l_ref=args.get("l_ref", "500n"),
            w_out=args.get("w_out", "2u"),
            l_out=args.get("l_out", "500n"),
            iref=args.get("iref", "20u"),
            vdd=float(args.get("vdd", 1.8)),
            dc_step=float(args.get("dc_step", 0.01)),
            polarity=str(args.get("polarity", "nmos")),
            sweep=args.get("sweep"),
            expected_ratio=args.get("expected_ratio"),
            nominal_vout=args.get("nominal_vout"),
            compliance_tolerance_pct=float(args.get("compliance_tolerance_pct", 5.0)),
            model_card=args.get("model_card"),
            include_path=include_path,
            workdir=run_dir,
            timeout=float(args.get("timeout", 30.0)),
            ngspice_bin=self.ngspice_bin,
            netlist_check=self._netlist_check,
        )
        return self._fit_sweep(payload, run_dir, args)

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Invoke a named SpiceAgent MCP tool and format its MCP CallToolResult."""
        handler = self._tool_handlers.get(name)
        if handler is None:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
            }
        try:
            if arguments is not None and not isinstance(arguments, dict):
                raise ToolExecutionError("Tool 'arguments' must be an object.")
            payload = handler(arguments or {})
            return {
                "isError": False,
                # Compact JSON keeps large waveform payloads cheap for the client/model.
                "content": [{"type": "text", "text": json.dumps(payload, separators=(",", ":"))}],
                "structuredContent": payload,
            }
        except Exception as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
            }

    def read_resource(self, uri: str) -> dict[str, Any]:
        """Return built-in testbench template contents for a SpiceAgent MCP resource URI."""
        templates = {
            "spiceagent://testbenches/cmos_inverter_dc": build_inverter_dc_netlist(),
            "spiceagent://testbenches/cmos_inverter_ac": build_inverter_ac_netlist(),
            "spiceagent://testbenches/current_mirror": build_current_mirror_netlist(),
        }
        if uri not in templates:
            raise KeyError(f"Unknown resource URI: {uri}")
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "text/plain",
                    "text": templates[uri],
                }
            ]
        }

    def handle_message(self, message: Any) -> Any:
        """Handle one decoded JSON-RPC message or batch; returns the response(s) or None."""
        if isinstance(message, list):
            if not message:
                return _error_response(None, -32600, "Invalid Request: empty batch.")
            responses = [r for r in (self.handle_jsonrpc(m) for m in message) if r is not None]
            return responses or None
        return self.handle_jsonrpc(message)

    def handle_jsonrpc(self, request: Any) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request and return a response dict (or None for notifications)."""
        if not isinstance(request, dict):
            return _error_response(None, -32600, "Invalid Request: expected a JSON object.")

        req_id = request.get("id")
        method = request.get("method")

        # Notifications (no id) and responses to server-initiated requests get no reply.
        if "id" not in request or req_id is None:
            return None
        if not isinstance(req_id, (str, int)) or isinstance(req_id, bool):
            return _error_response(None, -32600, "Invalid Request: 'id' must be a string or integer.")
        if not isinstance(method, str):
            if "result" in request or "error" in request:
                return None
            return _error_response(req_id, -32600, "Invalid Request: missing 'method'.")

        params = request.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _error_response(req_id, -32602, "Invalid params: 'params' must be an object.")

        try:
            result = self._dispatch(method, params)
        except JsonRpcError as exc:
            return _error_response(req_id, exc.code, exc.message)
        except Exception as exc:  # never let one request take the server down
            return _error_response(req_id, -32603, f"Internal error: {type(exc).__name__}: {exc}")
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            requested = params.get("protocolVersion")
            negotiated = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
            return {
                "protocolVersion": negotiated,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"listChanged": False},
                },
                "serverInfo": {
                    "name": "spiceagent",
                    "version": __version__,
                },
            }

        if method == "ping":
            return {}

        if method == "tools/list":
            return {"tools": _tool_definitions()}

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or tool_name not in self._tool_handlers:
                raise JsonRpcError(-32602, f"Unknown tool: {tool_name}")
            return self.call_tool(tool_name, params.get("arguments"))

        if method == "resources/list":
            return {"resources": _resource_definitions()}

        if method == "resources/templates/list":
            return {"resourceTemplates": []}

        if method == "resources/read":
            uri = params.get("uri", "")
            try:
                return self.read_resource(str(uri))
            except KeyError as exc:
                raise JsonRpcError(-32602, str(exc.args[0] if exc.args else exc)) from None

        raise JsonRpcError(-32601, f"Method not found: {method}")

    def serve_stdio(
        self,
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
    ) -> None:
        """Serve MCP JSON-RPC requests over stdio (supports newline and Content-Length framing)."""
        in_stream = stdin or sys.stdin.buffer
        out_stream = stdout or sys.stdout.buffer

        while True:
            raw_line = in_stream.readline()
            if not raw_line:
                break

            stripped = raw_line.strip()
            if not stripped:
                continue

            if stripped.lower().startswith(b"content-length:"):
                try:
                    content_length = int(stripped.split(b":", 1)[1].strip())
                except ValueError:
                    continue
                # Consume remaining headers until empty line
                while True:
                    hdr = in_stream.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                body = in_stream.read(content_length)
                framing = "lsp"
            else:
                body = stripped
                framing = "line"

            try:
                message = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                response: Any = _error_response(None, -32700, f"Parse error: {exc}")
            else:
                try:
                    response = self.handle_message(message)
                except Exception as exc:  # pragma: no cover - last-resort guard
                    response = _error_response(None, -32603, f"Internal error: {exc}")

            if response is not None:
                encoded = json.dumps(response).encode("utf-8")
                if framing == "lsp":
                    header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
                    out_stream.write(header + encoded)
                else:
                    out_stream.write(encoded + b"\n")
                out_stream.flush()


def _error_response(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

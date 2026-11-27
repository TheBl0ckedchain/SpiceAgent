"""MCP stdio JSON-RPC 2.0 server exposing SpiceAgent simulation & sizing tools."""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Any, BinaryIO, Callable

from spiceagent import __version__
from spiceagent.raw_parser import parse_raw_file
from spiceagent.runner import check_ngspice, run_netlist, run_netlist_file
from spiceagent.sweeps import (
    analyze_cmos_inverter,
    analyze_current_mirror,
    run_parameter_sweep,
)
from spiceagent.testbenches import (
    build_current_mirror_netlist,
    build_inverter_ac_netlist,
    build_inverter_dc_netlist,
)

MCP_PROTOCOL_VERSION = "2024-11-05"


class ToolExecutionError(Exception):
    """Raised when a tool call fails with invalid parameters or missing inputs."""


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
                "exit status, parsed logs/errors, and extracted .raw waveform plots."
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
                        "description": "Optional cap on number of waveform samples returned per trace.",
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
                    },
                },
            },
        },
        {
            "name": "run_parameter_sweep",
            "description": (
                "Run a multi-point parameter sweep over transistor geometries (W, L), bias sources, "
                "or circuit parameters and extract DC/AC/mirror metrics across all runs."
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
                    },
                    "metric_config": {
                        "type": "object",
                        "description": "Optional variable-name or metric target settings (e.g. target_v_m, i_ref).",
                    },
                    "timeout": {"type": "number", "default": 30.0},
                },
            },
        },
        {
            "name": "analyze_cmos_inverter",
            "description": (
                "Run built-in CMOS inverter DC VTC characterization (V_M, V_IL, V_IH, NM_L, NM_H, max DC gain) "
                "and optional W/L sweep or small-signal AC (-3 dB bandwidth) extraction."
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
                        "description": "Optional parameter sweep over e.g. wp or wn to tune switching threshold V_M.",
                    },
                    "target_v_m": {"type": "number", "description": "Target switching threshold (defaults to vdd/2)."},
                    "include_ac": {"type": "boolean", "default": False},
                    "ac_stop_hz": {"type": "number", "default": 1e11},
                    "model_card": {"type": "string"},
                    "include_path": {"type": "string"},
                    "timeout": {"type": "number", "default": 30.0},
                },
            },
        },
        {
            "name": "analyze_current_mirror",
            "description": (
                "Run built-in NMOS or PMOS current mirror verification and W/L sweep, reporting "
                "mirror ratio error, output compliance voltage V_out,min, and output resistance r_o."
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
                    "sweep": {"type": "object", "description": "Optional W/L or bias sweep spec."},
                    "expected_ratio": {"type": "number"},
                    "nominal_vout": {"type": "number"},
                    "compliance_tolerance_pct": {"type": "number", "default": 5.0},
                    "model_card": {"type": "string"},
                    "include_path": {"type": "string"},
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
    ) -> None:
        self.workspace_dir = Path(workspace_dir).resolve() if workspace_dir else Path.cwd().resolve()
        self.ngspice_bin = ngspice_bin
        self._tool_handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "check_ngspice": self._handle_check_ngspice,
            "run_spice_netlist": self._handle_run_spice_netlist,
            "parse_raw_file": self._handle_parse_raw_file,
            "run_parameter_sweep": self._handle_run_parameter_sweep,
            "analyze_cmos_inverter": self._handle_analyze_cmos_inverter,
            "analyze_current_mirror": self._handle_analyze_current_mirror,
        }

    def _resolve_path(self, raw_path: str) -> Path:
        candidate = Path(raw_path)
        return candidate if candidate.is_absolute() else (self.workspace_dir / candidate).resolve()

    def _new_run_dir(self, prefix: str) -> Path:
        run_root = self.workspace_dir / ".spiceagent_runs" / f"{prefix}_{uuid.uuid4().hex[:8]}"
        run_root.mkdir(parents=True, exist_ok=True)
        return run_root

    def _load_netlist_text(self, args: dict[str, Any]) -> str:
        netlist = args.get("netlist")
        netlist_path = args.get("netlist_path")
        if netlist and netlist_path:
            raise ToolExecutionError("Provide either 'netlist' or 'netlist_path', not both.")
        if netlist:
            return str(netlist)
        if netlist_path:
            resolved = self._resolve_path(str(netlist_path))
            if not resolved.is_file():
                raise ToolExecutionError(f"Netlist file not found: {resolved}")
            return resolved.read_text(encoding="utf-8")
        raise ToolExecutionError("Either 'netlist' or 'netlist_path' must be provided.")

    def _handle_check_ngspice(self, args: dict[str, Any]) -> dict[str, Any]:
        return check_ngspice(ngspice_bin=args.get("ngspice_bin") or self.ngspice_bin)

    def _handle_run_spice_netlist(self, args: dict[str, Any]) -> dict[str, Any]:
        parameters = args.get("parameters")
        include_data = bool(args.get("include_data", True))
        max_points = args.get("max_points")
        timeout = float(args.get("timeout", 30.0))

        netlist = args.get("netlist")
        netlist_path = args.get("netlist_path")
        if netlist and netlist_path:
            raise ToolExecutionError("Provide either 'netlist' or 'netlist_path', not both.")

        run_dir = self._new_run_dir("sim")
        if netlist_path and not parameters:
            resolved = self._resolve_path(str(netlist_path))
            result = run_netlist_file(
                resolved,
                workdir=run_dir,
                timeout=timeout,
                ngspice_bin=self.ngspice_bin,
            )
        else:
            text = self._load_netlist_text(args)
            result = run_netlist(
                text,
                parameters=parameters,
                workdir=run_dir,
                timeout=timeout,
                ngspice_bin=self.ngspice_bin,
            )
        return result.to_dict(include_data=include_data, max_points=max_points)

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
        return {
            "raw_path": str(resolved),
            "plot_count": len(plots),
            "plots": [p.to_dict(include_data=include_data, max_points=max_points) for p in plots],
        }

    def _handle_run_parameter_sweep(self, args: dict[str, Any]) -> dict[str, Any]:
        parameters = args.get("parameters")
        if not isinstance(parameters, dict) or not parameters:
            raise ToolExecutionError("'parameters' must be a non-empty dictionary.")
        text = self._load_netlist_text(args)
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
        )
        return sweep_result.to_dict()

    def _handle_analyze_cmos_inverter(self, args: dict[str, Any]) -> dict[str, Any]:
        run_dir = self._new_run_dir("inv")
        include_path = args.get("include_path")
        if include_path:
            include_path = str(self._resolve_path(str(include_path)))
        return analyze_cmos_inverter(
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
        )

    def _handle_analyze_current_mirror(self, args: dict[str, Any]) -> dict[str, Any]:
        run_dir = self._new_run_dir("mirror")
        include_path = args.get("include_path")
        if include_path:
            include_path = str(self._resolve_path(str(include_path)))
        return analyze_current_mirror(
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
        )

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Invoke a named SpiceAgent MCP tool and format its MCP CallToolResult."""
        handler = self._tool_handlers.get(name)
        if handler is None:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
            }
        try:
            payload = handler(arguments or {})
            return {
                "isError": False,
                "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
                "structuredContent": payload,
            }
        except Exception as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": str(exc)}],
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

    def handle_jsonrpc(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request and return a response dict (or None for notifications)."""
        req_id = request.get("id")
        method = request.get("method")
        params = request.get("params") or {}

        # Notifications have no id and expect no response.
        if req_id is None:
            return None

        if method == "initialize":
            client_proto = params.get("protocolVersion") or MCP_PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_proto,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": "spiceagent",
                        "version": __version__,
                    },
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _tool_definitions()}}

        if method == "tools/call":
            tool_name = params.get("name", "")
            arguments = params.get("arguments") or {}
            return {"jsonrpc": "2.0", "id": req_id, "result": self.call_tool(tool_name, arguments)}

        if method == "resources/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"resources": _resource_definitions()},
            }

        if method == "resources/read":
            uri = params.get("uri", "")
            try:
                return {"jsonrpc": "2.0", "id": req_id, "result": self.read_resource(uri)}
            except KeyError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": str(exc)},
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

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
                content_length = int(stripped.split(b":", 1)[1].strip())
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
                request = json.loads(body.decode("utf-8"))
                response = self.handle_jsonrpc(request)
            except json.JSONDecodeError as exc:
                response = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }

            if response is not None:
                encoded = json.dumps(response).encode("utf-8")
                if framing == "lsp":
                    header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
                    out_stream.write(header + encoded)
                else:
                    out_stream.write(encoded + b"\n")
                out_stream.flush()

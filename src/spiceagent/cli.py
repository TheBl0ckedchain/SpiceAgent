"""Command-line entrypoint for SpiceAgent MCP server and utilities."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from spiceagent.raw_parser import parse_raw_file
from spiceagent.runner import check_ngspice, run_netlist, run_netlist_file
from spiceagent.server import SpiceAgentServer


def _parse_param_overrides(items: list[str]) -> dict[str, str]:
    params: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"Invalid --param {item!r}; expected key=value.")
        key, val = item.split("=", 1)
        params[key.strip()] = val.strip()
    return params


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="spiceagent",
        description="SpiceAgent MCP server and ngspice batch automation CLI.",
    )
    parser.add_argument(
        "--workspace",
        default=None,
        help="Workspace directory for simulation runs (defaults to current directory).",
    )
    parser.add_argument(
        "--ngspice",
        default=None,
        help="Path to ngspice binary (defaults to SPICEAGENT_NGSPICE_BIN or PATH).",
    )

    sub = parser.add_subparsers(dest="command")

    serve_cmd = sub.add_parser("serve", help="Start the MCP stdio JSON-RPC server (default).")
    serve_cmd.add_argument("--workspace", default=None, dest="sub_workspace")
    serve_cmd.add_argument("--ngspice", default=None, dest="sub_ngspice")

    check_cmd = sub.add_parser("check", help="Check ngspice availability and version.")
    check_cmd.add_argument("--ngspice", default=None, dest="sub_ngspice")

    run_cmd = sub.add_parser("run", help="Run a SPICE netlist in headless batch mode.")
    run_cmd.add_argument("netlist", help="Path to .cir / .sp netlist file.")
    run_cmd.add_argument(
        "--param",
        action="append",
        default=[],
        help="Override .param (e.g. --param wn=2u). Repeatable.",
    )
    run_cmd.add_argument("--timeout", type=float, default=30.0)
    run_cmd.add_argument("--no-data", action="store_true", help="Omit waveform arrays from output.")

    raw_cmd = sub.add_parser("parse-raw", help="Parse an ngspice .raw file to JSON.")
    raw_cmd.add_argument("raw_file", help="Path to .raw file.")
    raw_cmd.add_argument("--summary", action="store_true", help="Omit trace sample arrays.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    workspace = getattr(args, "sub_workspace", None) or args.workspace
    ngspice_bin = getattr(args, "sub_ngspice", None) or args.ngspice

    if args.command in (None, "serve"):
        server = SpiceAgentServer(workspace_dir=workspace, ngspice_bin=ngspice_bin)
        server.serve_stdio()
        return 0

    if args.command == "check":
        info = check_ngspice(ngspice_bin=ngspice_bin)
        print(json.dumps(info, indent=2))
        return 0 if info.get("available") else 1

    if args.command == "run":
        if args.param:
            text = Path(args.netlist).read_text(encoding="utf-8")
            overrides = _parse_param_overrides(args.param)
            res = run_netlist(
                text,
                parameters=overrides,
                workdir=workspace,
                timeout=args.timeout,
                ngspice_bin=ngspice_bin,
            )
        else:
            res = run_netlist_file(
                args.netlist,
                workdir=workspace,
                timeout=args.timeout,
                ngspice_bin=ngspice_bin,
            )
        print(json.dumps(res.to_dict(include_data=not args.no_data), indent=2))
        return 0 if res.success else 1

    if args.command == "parse-raw":
        plots = parse_raw_file(args.raw_file)
        payload = [p.to_dict(include_data=not args.summary) for p in plots]
        print(json.dumps(payload, indent=2))
        return 0

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

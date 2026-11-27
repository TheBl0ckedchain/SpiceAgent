"""Command-line entrypoint for SpiceAgent MCP server and utilities."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from spiceagent.raw_parser import parse_raw_file
from spiceagent.runner import check_ngspice, run_netlist, run_netlist_file
from spiceagent.response import DEFAULT_MAX_RESPONSE_CHARS
from spiceagent.server import DEFAULT_MAX_RUNS, SpiceAgentServer


def _parse_param_overrides(items: list[str]) -> dict[str, str]:
    params: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"Invalid --param {item!r}; expected key=value.")
        key, val = item.split("=", 1)
        params[key.strip()] = val.strip()
    return params


def _add_serve_options(parser: argparse.ArgumentParser, *, dest_prefix: str) -> None:
    parser.add_argument(
        "--allow-outside-workspace",
        action="store_true",
        default=None,
        dest=f"{dest_prefix}allow_outside",
        help="Allow tool paths (netlists, .raw files, model includes) outside the workspace.",
    )
    parser.add_argument(
        "--allow-path",
        action="append",
        default=None,
        metavar="DIR",
        dest=f"{dest_prefix}allow_paths",
        help="Extra directory tree tool paths may point into (repeatable), e.g. --allow-path /tmp.",
    )
    parser.add_argument(
        "--allow-control",
        action="store_true",
        default=None,
        dest=f"{dest_prefix}allow_control",
        help="Permit .control blocks / *ng_script netlists (they can run shell commands; trusted use only).",
    )
    parser.add_argument(
        "--max-response-chars",
        type=int,
        default=None,
        dest=f"{dest_prefix}max_response_chars",
        help=f"Tool response size budget in characters (default {DEFAULT_MAX_RESPONSE_CHARS}).",
    )
    parser.add_argument(
        "--max-runs",
        type=int,
        default=None,
        dest=f"{dest_prefix}max_runs",
        help=(
            f"Keep at most N run directories under .spiceagent_runs (default {DEFAULT_MAX_RUNS}; "
            "0 disables pruning)."
        ),
    )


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

    _add_serve_options(parser, dest_prefix="")

    sub = parser.add_subparsers(dest="command")

    serve_cmd = sub.add_parser("serve", help="Start the MCP stdio JSON-RPC server (default).")
    serve_cmd.add_argument("--workspace", default=None, dest="sub_workspace")
    serve_cmd.add_argument("--ngspice", default=None, dest="sub_ngspice")
    _add_serve_options(serve_cmd, dest_prefix="sub_")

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
        allow_outside = bool(getattr(args, "sub_allow_outside", None) or args.allow_outside)
        max_runs = getattr(args, "sub_max_runs", None)
        if max_runs is None:
            max_runs = args.max_runs
        server = SpiceAgentServer(
            workspace_dir=workspace,
            ngspice_bin=ngspice_bin,
            allow_outside_workspace=allow_outside,
            allowed_paths=(getattr(args, "sub_allow_paths", None) or []) + (args.allow_paths or []),
            max_runs=DEFAULT_MAX_RUNS if max_runs is None else max_runs,
            allow_control=bool(getattr(args, "sub_allow_control", None) or args.allow_control),
            max_response_chars=(
                getattr(args, "sub_max_response_chars", None)
                or args.max_response_chars
                or DEFAULT_MAX_RESPONSE_CHARS
            ),
        )
        server.serve_stdio()
        return 0

    if args.command == "check":
        info = check_ngspice(ngspice_bin=ngspice_bin)
        print(json.dumps(info, indent=2))
        return 0 if info.get("available") else 1

    if args.command == "run":
        if args.param:
            source = Path(args.netlist).resolve()
            text = source.read_text(encoding="utf-8")
            overrides = _parse_param_overrides(args.param)
            res = run_netlist(
                text,
                parameters=overrides,
                workdir=workspace,
                # Never overwrite the source netlist when --workspace is its own folder.
                filename=f"{source.stem}.spiceagent{source.suffix or '.cir'}",
                timeout=args.timeout,
                ngspice_bin=ngspice_bin,
                include_base_dir=source.parent,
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

"""Headless ngspice batch runner with structured log, error, and .raw capture."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from spiceagent.models import RawPlot, SimulationResult
from spiceagent.netlist import (
    absolutize_include_paths,
    inject_parameters,
    known_parameter_names,
    unknown_parameters,
)
from spiceagent.safety import NetlistScan
from spiceagent.raw_parser import RawParseError, parse_raw_file

_ERROR_PATTERNS = (
    re.compile(r"^\s*error\b[:\s]", re.IGNORECASE),
    re.compile(r"\bno such (?:function|parameter|model|device|file)\b", re.IGNORECASE),
    re.compile(r"\bcannot compute\b", re.IGNORECASE),
    re.compile(r"\btimestep too small\b", re.IGNORECASE),
    re.compile(r"\bsingular matrix\b", re.IGNORECASE),
    re.compile(r"\bdoAnalyses:.*\baborted\b", re.IGNORECASE),
    re.compile(r"\bsimulation\(s\) aborted\b", re.IGNORECASE),
    re.compile(r"\bcan't find init file\b", re.IGNORECASE),
)

# Warnings that mean the simulated circuit differs from the submitted one.
_PROMOTED_WARNING_PATTERNS = (
    re.compile(r"\bis not a valid .* (?:instance )?line, ignored\b", re.IGNORECASE),
    re.compile(r"\bunknown (?:subckt|model|device)\b", re.IGNORECASE),
)

_WARNING_PATTERNS = (
    re.compile(r"^\s*warning\b[:\s]", re.IGNORECASE),
    re.compile(r"\bmodel parameter .* not found\b", re.IGNORECASE),
)


def find_ngspice(ngspice_bin: str | None = None) -> str | None:
    """Resolve the ngspice binary path from argument, env var, or PATH."""
    candidates = [
        ngspice_bin,
        os.environ.get("SPICEAGENT_NGSPICE_BIN"),
        shutil.which("ngspice"),
    ]
    for candidate in candidates:
        if not candidate:
            continue
        resolved = shutil.which(candidate) if os.sep not in candidate else candidate
        if resolved and Path(resolved).is_file():
            return str(resolved)
    return None


def check_ngspice(ngspice_bin: str | None = None, timeout: float = 5.0) -> dict[str, Any]:
    """Check whether ngspice is available and return its version banner."""
    binary = find_ngspice(ngspice_bin)
    if binary is None:
        return {
            "available": False,
            "binary": None,
            "version": None,
            "error": (
                "ngspice executable not found on PATH or in SPICEAGENT_NGSPICE_BIN. "
                "Install ngspice (e.g., `apt install ngspice`, `pacman -S ngspice`, or `brew install ngspice`)."
            ),
        }

    try:
        proc = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        banner = (proc.stdout or proc.stderr or "").strip()
        version_line = "ngspice"
        for raw_line in banner.splitlines():
            cleaned = raw_line.strip().strip("*").strip()
            if cleaned:
                version_line = cleaned
                break
        return {
            "available": True,
            "binary": binary,
            "version": version_line,
            "returncode": proc.returncode,
        }
    except Exception as exc:  # pragma: no cover - defensive guard
        return {
            "available": False,
            "binary": binary,
            "version": None,
            "error": f"Failed to execute {binary} --version: {exc}",
        }


def parse_spice_log(log_text: str) -> tuple[list[str], list[str]]:
    """Extract structured error and warning lines from ngspice output logs.

    * An error line ending in ':' (e.g. "Error on line 4 or its substitute:") is joined with
      its indented detail lines, which carry the offending netlist line and the actual cause.
    * Lines starting with "Warning" are warnings, unless they indicate that part of the
      circuit was dropped (e.g. "... is not a valid resistor instance line, ignored!").
    """
    errors: list[str] = []
    warnings: list[str] = []
    seen_err: set[str] = set()
    seen_warn: set[str] = set()

    raw_lines = log_text.splitlines()
    idx = 0
    while idx < len(raw_lines):
        line = raw_lines[idx].strip()
        idx += 1
        if not line:
            continue
        is_warning = line.lower().startswith("warning")
        if is_warning and any(pat.search(line) for pat in _PROMOTED_WARNING_PATTERNS):
            entry, target, seen = line, errors, seen_err
        elif not is_warning and any(pat.search(line) for pat in _ERROR_PATTERNS):
            entry, target, seen = line, errors, seen_err
            if line.endswith(":"):
                details: list[str] = []
                while idx < len(raw_lines) and len(details) < 4:
                    nxt = raw_lines[idx]
                    if not nxt.strip() or not nxt[:1].isspace():
                        break
                    details.append(nxt.strip())
                    idx += 1
                if details:
                    entry = f"{line} {' | '.join(details)}"
        elif is_warning or any(pat.search(line) for pat in _WARNING_PATTERNS):
            entry, target, seen = line, warnings, seen_warn
        else:
            continue
        if entry not in seen:
            target.append(entry)
            seen.add(entry)
    return errors, warnings


class UnknownParameterError(ValueError):
    """Raised when overridden/swept parameter names do not exist in the netlist."""


def check_parameter_names(netlist_text: str, names: list[str] | set[str]) -> None:
    """Raise UnknownParameterError if any name is neither defined nor referenced by the netlist."""
    unknown = unknown_parameters(netlist_text, list(names))
    if unknown:
        known = sorted(known_parameter_names(netlist_text))
        raise UnknownParameterError(
            f"Unknown parameter(s) {', '.join(repr(n) for n in unknown)}: not defined by a .param statement "
            f"or referenced in a {{...}} expression of the netlist or its includes, so overriding them would "
            f"have no effect. Known parameters: {', '.join(known) or 'none'}."
        )


def run_netlist(
    netlist_text: str,
    *,
    parameters: dict[str, float | str] | None = None,
    workdir: str | Path | None = None,
    filename: str = "circuit.cir",
    timeout: float = 30.0,
    ngspice_bin: str | None = None,
    keep_files: bool = True,
    include_base_dir: str | Path | None = None,
    netlist_check: Callable[[str, Path], NetlistScan] | None = None,
    strict_parameters: bool = True,
) -> SimulationResult:
    """Write a netlist to disk (with optional parameter overrides) and run ngspice -b.

    `include_base_dir` is the directory relative `.include` / `.lib` paths should be
    resolved against (typically the original netlist's folder or the workspace),
    since the netlist itself is written into a separate run directory.
    """
    if include_base_dir is not None:
        netlist_text = absolutize_include_paths(netlist_text, include_base_dir)
    scan_base = Path(include_base_dir) if include_base_dir is not None else Path(workdir or Path.cwd())
    scan = netlist_check(netlist_text, scan_base) if netlist_check is not None else None
    if parameters and strict_parameters:
        check_parameter_names(scan.combined_text if scan else netlist_text, list(parameters))
    if parameters:
        netlist_text = inject_parameters(netlist_text, parameters)

    managed_temp = workdir is None
    run_dir = (
        Path(tempfile.mkdtemp(prefix="spiceagent_"))
        if managed_temp
        else Path(workdir).resolve()
    )
    run_dir.mkdir(parents=True, exist_ok=True)
    netlist_path = run_dir / filename
    netlist_path.write_text(netlist_text, encoding="utf-8")

    try:
        return run_netlist_file(
            netlist_path,
            workdir=run_dir,
            timeout=timeout,
            ngspice_bin=ngspice_bin,
        )
    finally:
        if managed_temp and not keep_files:
            shutil.rmtree(run_dir, ignore_errors=True)


def run_netlist_file(
    netlist_path: str | Path,
    *,
    workdir: str | Path | None = None,
    raw_path: str | Path | None = None,
    timeout: float = 30.0,
    ngspice_bin: str | None = None,
) -> SimulationResult:
    """Execute an existing SPICE netlist file with `ngspice -b`."""
    netlist_file = Path(netlist_path).resolve()
    if not netlist_file.is_file():
        return SimulationResult(
            success=False,
            returncode=-1,
            netlist_path=str(netlist_file),
            raw_path=None,
            stdout="",
            stderr="",
            log="",
            errors=[f"Netlist file not found: {netlist_file}"],
        )

    binary = find_ngspice(ngspice_bin)
    if binary is None:
        return SimulationResult(
            success=False,
            returncode=-1,
            netlist_path=str(netlist_file),
            raw_path=None,
            stdout="",
            stderr="",
            log="",
            errors=[
                "ngspice executable not found on PATH or in SPICEAGENT_NGSPICE_BIN."
            ],
        )

    run_dir = Path(workdir).resolve() if workdir else netlist_file.parent
    run_dir.mkdir(parents=True, exist_ok=True)
    out_raw = Path(raw_path).resolve() if raw_path else run_dir / f"{netlist_file.stem}.raw"
    out_log = run_dir / f"{netlist_file.stem}.log"

    cmd = [binary, "-b", "-r", str(out_raw), "-o", str(out_log), str(netlist_file)]

    start = time.monotonic()
    timed_out = False
    stdout = ""
    stderr = ""
    returncode = -1

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(run_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        returncode = proc.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""

    elapsed = time.monotonic() - start
    file_log = out_log.read_text(encoding="utf-8", errors="replace") if out_log.is_file() else ""
    combined_log = "\n".join(part for part in (file_log, stdout, stderr) if part).strip()

    errors, warnings = parse_spice_log(combined_log)
    if timed_out:
        errors.insert(0, f"ngspice timed out after {timeout}s.")

    plots: list[RawPlot] = []
    resolved_raw: str | None = None
    if out_raw.is_file() and out_raw.stat().st_size > 0:
        resolved_raw = str(out_raw)
        try:
            plots = parse_raw_file(out_raw)
        except RawParseError as exc:
            message = f"Failed to parse .raw output ({out_raw}): {exc}"
            # A partial .raw after a failed run is a symptom, not the cause.
            (warnings if (errors or timed_out or returncode != 0) else errors).append(message)

    success = (not timed_out) and (returncode == 0) and (len(errors) == 0)
    return SimulationResult(
        success=success,
        returncode=returncode,
        netlist_path=str(netlist_file),
        raw_path=resolved_raw,
        stdout=stdout,
        stderr=stderr,
        log=combined_log,
        errors=errors,
        warnings=warnings,
        plots=plots,
        elapsed_seconds=elapsed,
        timed_out=timed_out,
    )

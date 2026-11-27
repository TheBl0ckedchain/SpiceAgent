"""Headless ngspice batch runner with structured log, error, and .raw capture."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from spiceagent.models import RawPlot, SimulationResult
from spiceagent.netlist import absolutize_include_paths, inject_parameters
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
    """Extract structured error and warning lines from ngspice output logs."""
    errors: list[str] = []
    warnings: list[str] = []
    seen_err: set[str] = set()
    seen_warn: set[str] = set()

    for raw_line in log_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if any(pat.search(line) for pat in _ERROR_PATTERNS):
            if line not in seen_err:
                errors.append(line)
                seen_err.add(line)
        elif any(pat.search(line) for pat in _WARNING_PATTERNS):
            if line not in seen_warn:
                warnings.append(line)
                seen_warn.add(line)
    return errors, warnings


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
) -> SimulationResult:
    """Write a netlist to disk (with optional parameter overrides) and run ngspice -b.

    `include_base_dir` is the directory relative `.include` / `.lib` paths should be
    resolved against (typically the original netlist's folder or the workspace),
    since the netlist itself is written into a separate run directory.
    """
    if include_base_dir is not None:
        netlist_text = absolutize_include_paths(netlist_text, include_base_dir)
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
            errors.append(f"Failed to parse .raw output ({out_raw}): {exc}")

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

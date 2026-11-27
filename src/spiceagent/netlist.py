"""SPICE netlist parameter injection and parameter-sweep grid expansion."""

from __future__ import annotations

import itertools
import math
import re
from typing import Any

_SPICE_SUFFIXES: dict[str, float] = {
    "t": 1e12,
    "g": 1e9,
    "meg": 1e6,
    "k": 1e3,
    "mil": 25.4e-6,
    "m": 1e-3,
    "u": 1e-6,
    "n": 1e-9,
    "p": 1e-12,
    "f": 1e-15,
}

_VALUE_RE = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(meg|mil|[tgkmunpf])?.*$",
    re.IGNORECASE,
)

_PARAM_LINE_RE = re.compile(r"^(\s*\.param\b)(.*)$", re.IGNORECASE)
_ASSIGN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(\S+)")


def parse_spice_value(value: float | int | str) -> float:
    """Convert a numeric literal or SPICE engineering string (e.g. '1.8u', '10k') to float."""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    match = _VALUE_RE.match(text)
    if not match:
        raise ValueError(f"Cannot parse SPICE numeric value: {value!r}")
    mantissa = float(match.group(1))
    suffix = match.group(2)
    scale = _SPICE_SUFFIXES[suffix.lower()] if suffix else 1.0
    return mantissa * scale


def format_spice_value(value: float | int | str) -> str:
    """Format a parameter value into a clean SPICE-compatible numeric literal."""
    if isinstance(value, str):
        # Validate if it parses cleanly; preserve expression strings if wrapped in braces
        stripped = value.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            return stripped
        numeric = parse_spice_value(stripped)
        return f"{numeric:.8g}"
    return f"{float(value):.8g}"


def inject_parameters(netlist_text: str, parameters: dict[str, float | int | str]) -> str:
    """Inject or override `.param key=value` definitions inside a SPICE netlist."""
    if not parameters:
        return netlist_text

    normalized: dict[str, tuple[str, str]] = {
        key.lower(): (key, format_spice_value(val)) for key, val in parameters.items()
    }
    remaining = dict(normalized)

    lines = netlist_text.splitlines()
    out_lines: list[str] = []

    for line in lines:
        param_match = _PARAM_LINE_RE.match(line)
        if param_match:
            prefix, body = param_match.group(1), param_match.group(2)

            def _replace_assign(m: re.Match[str]) -> str:
                name = m.group(1)
                lowered = name.lower()
                if lowered in normalized:
                    remaining.pop(lowered, None)
                    return f"{name}={normalized[lowered][1]}"
                return m.group(0)

            updated_body = _ASSIGN_RE.sub(_replace_assign, body)
            out_lines.append(f"{prefix}{updated_body}")
        else:
            out_lines.append(line)

    if remaining:
        new_assigns = " ".join(f"{orig_name}={val_str}" for orig_name, val_str in remaining.values())
        param_stmt = f".param {new_assigns}"

        # Insert before `.end` if present, otherwise append at the end.
        inserted = False
        for idx in range(len(out_lines) - 1, -1, -1):
            if out_lines[idx].strip().lower() == ".end":
                out_lines.insert(idx, param_stmt)
                inserted = True
                break
        if not inserted:
            out_lines.append(param_stmt)

    trailing_nl = "\n" if netlist_text.endswith("\n") else ""
    return "\n".join(out_lines) + trailing_nl


def _expand_single_param(spec: Any) -> list[float]:
    if isinstance(spec, (list, tuple)):
        if not spec:
            raise ValueError("Sweep parameter list cannot be empty.")
        return [parse_spice_value(v) for v in spec]

    if isinstance(spec, (int, float, str)):
        return [parse_spice_value(spec)]

    if isinstance(spec, dict):
        if "values" in spec:
            values = spec["values"]
            if not isinstance(values, (list, tuple)) or not values:
                raise ValueError("'values' must be a non-empty list.")
            return [parse_spice_value(v) for v in values]

        if "start" not in spec or "stop" not in spec:
            raise ValueError("Range sweep spec requires 'start' and 'stop'.")
        start = parse_spice_value(spec["start"])
        stop = parse_spice_value(spec["stop"])

        if "step" in spec:
            step = parse_spice_value(spec["step"])
            if step == 0:
                raise ValueError("Sweep 'step' cannot be zero.")
            if (stop - start) * step < 0:
                raise ValueError("Sweep 'step' sign must move from 'start' toward 'stop'.")
            values: list[float] = []
            cur = start
            eps = abs(step) * 1e-9
            if step > 0:
                while cur <= stop + eps:
                    values.append(float(f"{cur:.12g}"))
                    cur += step
            else:
                while cur >= stop - eps:
                    values.append(float(f"{cur:.12g}"))
                    cur += step
            return values

        if "points" in spec:
            points = int(spec["points"])
            if points < 1:
                raise ValueError("Sweep 'points' must be >= 1.")
            if points == 1:
                return [start]
            scale = str(spec.get("scale", "linear")).lower()
            if scale == "log" or spec.get("log") is True:
                if start <= 0 or stop <= 0:
                    raise ValueError("Logarithmic sweep requires positive 'start' and 'stop'.")
                log_start = math.log10(start)
                log_stop = math.log10(stop)
                return [
                    float(f"{10 ** (log_start + i * (log_stop - log_start) / (points - 1)):.12g}")
                    for i in range(points)
                ]
            return [
                float(f"{start + i * (stop - start) / (points - 1):.12g}")
                for i in range(points)
            ]

        raise ValueError("Range sweep spec requires either 'step' or 'points'.")

    raise TypeError(f"Unsupported sweep specification: {spec!r}")


def expand_sweep_grid(parameters: dict[str, Any]) -> list[dict[str, float]]:
    """Expand a parameter sweep specification into a list of parameter dictionaries."""
    if not parameters:
        return [{}]

    keys = list(parameters.keys())
    value_lists = [_expand_single_param(parameters[k]) for k in keys]
    grid: list[dict[str, float]] = []
    for combo in itertools.product(*value_lists):
        grid.append(dict(zip(keys, combo)))
    return grid

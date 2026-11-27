"""SPICE netlist parameter injection and parameter-sweep grid expansion."""

from __future__ import annotations

import itertools
import math
import re
from pathlib import Path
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

# A plain numeric literal with optional SPICE scale suffix / unit letters (e.g. 2u, 10kohm).
_LITERAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?[A-Za-z]*$")
_PARAM_LINE_RE = re.compile(r"^(\s*\.param\b)(.*)$", re.IGNORECASE)
_PARAM_NAME_RE = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_]*)(\([^)]*\))?\s*=\s*")
_INCLUDE_RE = re.compile(r"^(\s*\.(?:include|inc|lib)\b\s+)(\"[^\"]*\"|'[^']*'|\S+)(.*)$", re.IGNORECASE)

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


def _read_param_value(body: str, pos: int) -> int | None:
    """Return the end index of the `.param` value starting at `pos` (braces/quotes aware)."""
    if pos >= len(body):
        return None
    opener = body[pos]
    if opener in "{'\"":
        closer = {"{": "}", "'": "'", '"': '"'}[opener]
        depth = 0
        for idx in range(pos, len(body)):
            ch = body[idx]
            if opener == "{" and ch == "{":
                depth += 1
            elif ch == closer and (opener != "{" or depth == 1):
                if idx == pos:
                    continue
                return idx + 1
            elif opener == "{" and ch == "}":
                depth -= 1
        return None
    end = pos
    while end < len(body) and not body[end].isspace():
        end += 1
    return end


def _parse_param_assignments(body: str) -> list[tuple[str, str, str]] | None:
    """Split a `.param` body into (name, signature, value) triples, or None if unparseable."""
    assigns: list[tuple[str, str, str]] = []
    pos = 0
    while True:
        while pos < len(body) and (body[pos].isspace() or body[pos] == ","):
            pos += 1
        if pos >= len(body):
            return assigns
        if body[pos] in ";$":  # trailing inline comment
            return assigns
        match = _PARAM_NAME_RE.match(body, pos)
        if not match:
            return None
        end = _read_param_value(body, match.end())
        if end is None:
            return None
        assigns.append((match.group(1), match.group(2) or "", body[match.end() : end]))
        pos = end


def inject_parameters(netlist_text: str, parameters: dict[str, float | int | str]) -> str:
    """Inject or override `.param key=value` definitions inside a SPICE netlist.

    Handles spaces around `=`, brace/quote expressions containing spaces, and `+`
    continuation lines. A rewritten `.param` statement is emitted on a single line.
    """
    if not parameters:
        return netlist_text

    normalized: dict[str, tuple[str, str]] = {
        key.lower(): (key, format_spice_value(val)) for key, val in parameters.items()
    }
    remaining = dict(normalized)

    lines = netlist_text.splitlines()
    out_lines: list[str] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        param_match = _PARAM_LINE_RE.match(line)
        if not param_match:
            out_lines.append(line)
            idx += 1
            continue

        # Gather `+` continuation lines into one logical statement.
        stmt_lines = [line]
        body = param_match.group(2)
        idx += 1
        while idx < len(lines) and lines[idx].lstrip().startswith("+"):
            stmt_lines.append(lines[idx])
            body += " " + lines[idx].lstrip()[1:]
            idx += 1

        assigns = _parse_param_assignments(body)
        if assigns is None:
            out_lines.extend(stmt_lines)
            continue

        changed = False
        rebuilt: list[str] = []
        for name, signature, value in assigns:
            lowered = name.lower()
            if not signature and lowered in normalized:
                remaining.pop(lowered, None)
                value = normalized[lowered][1]
                changed = True
            rebuilt.append(f"{name}{signature}={value}")
        if changed:
            out_lines.append(f"{param_match.group(1)} {' '.join(rebuilt)}")
        else:
            out_lines.extend(stmt_lines)

    if remaining:
        new_assigns = " ".join(f"{orig_name}={val_str}" for orig_name, val_str in remaining.values())
        param_stmt = f".param {new_assigns}"

        # Insert before `.end` if present, otherwise append at the end.
        inserted = False
        for pos in range(len(out_lines) - 1, -1, -1):
            if out_lines[pos].strip().lower() == ".end":
                out_lines.insert(pos, param_stmt)
                inserted = True
                break
        if not inserted:
            out_lines.append(param_stmt)

    trailing_nl = "\n" if netlist_text.endswith("\n") else ""
    return "\n".join(out_lines) + trailing_nl


def extract_param_values(netlist_text: str) -> dict[str, float]:
    """Return top-level `.param` definitions that are plain numeric literals (lower-cased keys).

    Expressions (`{...}`), function definitions, and `.subckt`-local params are skipped.
    """
    values: dict[str, float] = {}
    lines = netlist_text.splitlines()
    depth = 0
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        lowered = line.strip().lower()
        idx += 1
        if lowered.startswith(".subckt"):
            depth += 1
            continue
        if lowered.startswith(".ends"):
            depth = max(0, depth - 1)
            continue
        match = _PARAM_LINE_RE.match(line)
        if not match or depth:
            continue
        body = match.group(2)
        while idx < len(lines) and lines[idx].lstrip().startswith("+"):
            body += " " + lines[idx].lstrip()[1:]
            idx += 1
        for name, signature, value in _parse_param_assignments(body) or []:
            if signature:
                continue
            if _LITERAL_RE.match(value):
                values[name.lower()] = parse_spice_value(value)
    return values


_FILE_PARAM_RE = re.compile(r"\b([A-Za-z_]*file)(\s*=\s*)(\"[^\"]*\"|'[^']*'|[^\s()]+)", re.IGNORECASE)


def _absolutize_file_params(line: str, base: Path) -> str:
    """Rewrite relative `file=` / `input_file=` values (PWL, filesource, ...) against `base`."""
    if line.lstrip().startswith("*") or "file" not in line.lower():
        return line

    def repl(match: re.Match[str]) -> str:
        token = match.group(3)
        quoted = len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'"
        text = token[1:-1] if quoted else token
        if not text or text.startswith("{") or Path(text).expanduser().is_absolute():
            return match.group(0)
        resolved = (base / Path(text).expanduser()).resolve()
        return f'{match.group(1)}{match.group(2)}"{resolved}"'

    return _FILE_PARAM_RE.sub(repl, line)


_BRACE_EXPR_RE = re.compile(r"\{([^{}]*)\}|'([^']*)'")
_IDENT_RE = re.compile(r"(?<![\w.])[A-Za-z_][A-Za-z0-9_]*")


def known_parameter_names(netlist_text: str) -> set[str]:
    """Names a `.param` override can meaningfully target (lower-cased).

    That is every name defined by a `.param` statement (anywhere, including `.subckt`
    bodies) plus every identifier referenced inside `{...}` or `'...'` expressions.
    """
    names: set[str] = set()
    lines = netlist_text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        idx += 1
        if line.lstrip().startswith("*"):
            continue
        match = _PARAM_LINE_RE.match(line)
        if match:
            body = match.group(2)
            while idx < len(lines) and lines[idx].lstrip().startswith("+"):
                body += " " + lines[idx].lstrip()[1:]
                idx += 1
            for name, signature, value in _parse_param_assignments(body) or []:
                if not signature:
                    names.add(name.lower())
                names.update(tok.lower() for tok in _IDENT_RE.findall(value))
            continue
        for brace, quoted in _BRACE_EXPR_RE.findall(line):
            names.update(tok.lower() for tok in _IDENT_RE.findall(brace or quoted))
    return names


def unknown_parameters(netlist_text: str, parameter_names: list[str] | set[str]) -> list[str]:
    """Return the requested parameter names that the netlist neither defines nor references."""
    known = known_parameter_names(netlist_text)
    return [name for name in parameter_names if name.lower() not in known]


def absolutize_include_paths(netlist_text: str, base_dir: str | Path) -> str:
    """Rewrite relative `.include` / `.inc` / `.lib file section` paths against `base_dir`.

    Needed whenever a netlist is copied into a different run directory, so that
    relative model/library references keep resolving to the original location.
    `.lib <section>` headers (single argument, as used inside library files) are left alone.
    """
    base = Path(base_dir)
    out_lines: list[str] = []
    for line in netlist_text.splitlines():
        match = _INCLUDE_RE.match(line)
        if not match:
            out_lines.append(_absolutize_file_params(line, base))
            continue
        prefix, raw_path, rest = match.groups()
        is_lib = prefix.strip().lower().startswith(".lib")
        if is_lib and not rest.strip():
            out_lines.append(line)
            continue
        path_text = raw_path[1:-1] if raw_path[:1] in "\"'" and len(raw_path) >= 2 else raw_path
        candidate = Path(path_text).expanduser()
        if candidate.is_absolute():
            out_lines.append(line)
            continue
        resolved = (base / candidate).resolve()
        out_lines.append(f'{prefix}"{resolved}"{rest}')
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

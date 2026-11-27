"""Parser for ngspice ASCII and binary .raw simulation output files."""

from __future__ import annotations

import re
import struct
from pathlib import Path

from spiceagent.models import RawPlot, RawVariable

_HEADER_PREFIXES = (
    "title:",
    "date:",
    "plotname:",
    "flags:",
    "no. variables:",
    "no. points:",
    "dimensions:",
    "command:",
    "option:",
)


class RawParseError(ValueError):
    """Raised when an ngspice .raw file cannot be parsed."""


def parse_raw_file(path: str | Path) -> list[RawPlot]:
    """Parse an ngspice .raw file (binary or ASCII, single or multi-plot)."""
    raw_bytes = Path(path).read_bytes()
    return parse_raw_bytes(raw_bytes)


def parse_raw_bytes(raw_bytes: bytes) -> list[RawPlot]:
    """Parse raw bytes of an ngspice .raw file into a list of RawPlot objects."""
    if not raw_bytes.strip():
        raise RawParseError("Empty .raw payload.")

    plots: list[RawPlot] = []
    offset = 0
    total_len = len(raw_bytes)

    while offset < total_len:
        # Skip leading whitespace/newlines between concatenated plots
        while offset < total_len and raw_bytes[offset : offset + 1] in (b"\r", b"\n", b" ", b"\t"):
            offset += 1
        if offset >= total_len:
            break

        plot, next_offset = _parse_single_plot(raw_bytes, offset)
        plots.append(plot)
        if next_offset <= offset:
            break
        offset = next_offset

    if not plots:
        raise RawParseError("No plots found in .raw payload.")
    return plots


def _read_line(buf: bytes, offset: int) -> tuple[str, int]:
    nl_idx = buf.find(b"\n", offset)
    if nl_idx == -1:
        line_bytes = buf[offset:]
        next_offset = len(buf)
    else:
        line_bytes = buf[offset:nl_idx]
        next_offset = nl_idx + 1
    return line_bytes.decode("utf-8", errors="replace").rstrip("\r"), next_offset


def _parse_single_plot(buf: bytes, offset: int) -> tuple[RawPlot, int]:
    title = ""
    date = ""
    plotname = ""
    flags: list[str] = []
    n_vars: int | None = None
    n_points: int | None = None
    variables: list[RawVariable] = []

    in_variables = False
    mode: str | None = None
    pos = offset

    while pos < len(buf):
        line, next_pos = _read_line(buf, pos)
        stripped = line.strip()

        if not stripped:
            pos = next_pos
            continue

        lowered = stripped.lower()
        if lowered == "binary:":
            mode = "binary"
            pos = next_pos
            break
        if lowered == "values:":
            mode = "values"
            pos = next_pos
            break

        if in_variables:
            # Check if a new top-level header key starts (non-indented or known header)
            if any(lowered.startswith(prefix) for prefix in _HEADER_PREFIXES):
                in_variables = False
            else:
                var = _parse_variable_line(stripped)
                if var is not None:
                    variables.append(var)
                    pos = next_pos
                    if n_vars is not None and len(variables) >= n_vars:
                        in_variables = False
                    continue

        if lowered.startswith("title:"):
            title = stripped.split(":", 1)[1].strip()
        elif lowered.startswith("date:"):
            date = stripped.split(":", 1)[1].strip()
        elif lowered.startswith("plotname:"):
            plotname = stripped.split(":", 1)[1].strip()
        elif lowered.startswith("flags:"):
            flags = stripped.split(":", 1)[1].strip().split()
        elif lowered.startswith("no. variables:"):
            n_vars = int(stripped.split(":", 1)[1].strip())
        elif lowered.startswith("no. points:"):
            n_points = int(stripped.split(":", 1)[1].strip())
        elif lowered.startswith("variables:"):
            in_variables = True
            remainder = stripped.split(":", 1)[1].strip()
            if remainder:
                var = _parse_variable_line(remainder)
                if var is not None:
                    variables.append(var)
        pos = next_pos

    if mode is None:
        raise RawParseError("Missing 'Binary:' or 'Values:' section in .raw header.")
    if n_vars is None:
        n_vars = len(variables)
    if n_points is None:
        raise RawParseError("Missing 'No. Points:' in .raw header.")
    if len(variables) != n_vars:
        raise RawParseError(f"Expected {n_vars} variables in header, found {len(variables)}.")

    is_complex = "complex" in [f.lower() for f in flags]

    if mode == "binary":
        data, end_pos = _parse_binary_data(buf, pos, variables, n_points, is_complex)
    else:
        data, end_pos = _parse_ascii_data(buf, pos, variables, n_points, is_complex)

    plot = RawPlot(
        title=title,
        date=date,
        plotname=plotname,
        flags=flags,
        variables=variables,
        n_points=n_points,
        data=data,
    )
    return plot, end_pos


def _parse_variable_line(line: str) -> RawVariable | None:
    parts = line.split()
    if len(parts) < 3:
        return None
    try:
        idx = int(parts[0])
    except ValueError:
        return None
    name = parts[1]
    var_type = parts[2]
    return RawVariable(index=idx, name=name, var_type=var_type)


def _parse_binary_data(
    buf: bytes,
    offset: int,
    variables: list[RawVariable],
    n_points: int,
    is_complex: bool,
) -> tuple[dict[str, list[float | complex]], int]:
    n_vars = len(variables)
    floats_per_value = 2 if is_complex else 1
    expected_doubles = n_points * n_vars * floats_per_value
    expected_bytes = expected_doubles * 8

    if offset + expected_bytes > len(buf):
        raise RawParseError(
            f"Truncated binary .raw data: expected {expected_bytes} bytes, "
            f"got {len(buf) - offset}."
        )

    # ngspice writes native IEEE-754 float64 values.
    unpacked = struct.unpack_from(f"={expected_doubles}d", buf, offset)
    data: dict[str, list[float | complex]] = {v.name: [] for v in variables}

    if is_complex:
        idx = 0
        for _ in range(n_points):
            for var in variables:
                re_val = unpacked[idx]
                im_val = unpacked[idx + 1]
                data[var.name].append(complex(re_val, im_val))
                idx += 2
    else:
        idx = 0
        for _ in range(n_points):
            for var in variables:
                data[var.name].append(float(unpacked[idx]))
                idx += 1

    return data, offset + expected_bytes


def _parse_ascii_scalar(token: str, is_complex: bool) -> float | complex:
    if is_complex:
        if "," in token:
            re_s, im_s = token.split(",", 1)
            return complex(float(re_s), float(im_s))
        return complex(float(token), 0.0)
    return float(token)


def _parse_ascii_data(
    buf: bytes,
    offset: int,
    variables: list[RawVariable],
    n_points: int,
    is_complex: bool,
) -> tuple[dict[str, list[float | complex]], int]:
    n_vars = len(variables)
    data: dict[str, list[float | complex]] = {v.name: [] for v in variables}

    pos = offset
    points_read = 0
    current_point_vals: list[float | complex] = []
    expecting_point_index = True

    while pos < len(buf) and points_read < n_points:
        line, next_pos = _read_line(buf, pos)
        stripped = line.strip()

        if not stripped:
            pos = next_pos
            continue

        # Detect start of a concatenated subsequent plot header
        if expecting_point_index and re.match(r"^[A-Za-z][A-Za-z0-9. ]*:", stripped):
            break

        tokens = stripped.split()
        if expecting_point_index and tokens:
            # First token on a point's first line is the integer point index.
            try:
                int(tokens[0])
                tokens = tokens[1:]
                expecting_point_index = False
            except ValueError:
                pass

        for tok in tokens:
            current_point_vals.append(_parse_ascii_scalar(tok, is_complex))
            if len(current_point_vals) == n_vars:
                for var, val in zip(variables, current_point_vals):
                    data[var.name].append(val)
                current_point_vals = []
                points_read += 1
                expecting_point_index = True
                if points_read == n_points:
                    break

        pos = next_pos

    if points_read != n_points:
        raise RawParseError(
            f"Truncated ASCII .raw data: expected {n_points} points, parsed {points_read}."
        )

    return data, pos


def extract_real_vector(plot: RawPlot, name: str) -> list[float]:
    """Extract a real-valued vector (converting complex numbers to real part)."""
    vals = plot.get_variable(name)
    return [v.real if isinstance(v, complex) else float(v) for v in vals]


def extract_complex_vector(plot: RawPlot, name: str) -> list[complex]:
    """Extract a complex-valued vector."""
    vals = plot.get_variable(name)
    return [v if isinstance(v, complex) else complex(float(v), 0.0) for v in vals]

"""Tests for ngspice binary and ASCII .raw waveform parsing."""

from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from spiceagent.raw_parser import (
    RawParseError,
    extract_complex_vector,
    extract_real_vector,
    parse_raw_bytes,
    parse_raw_file,
)


def _build_binary_raw(
    title: str,
    plotname: str,
    is_complex: bool,
    variables: list[tuple[str, str]],
    rows: list[list[float | complex]],
) -> bytes:
    flag = "complex" if is_complex else "real"
    lines = [
        f"Title: {title}",
        "Date: Fri Nov 27 05:55:00 2026",
        f"Plotname: {plotname}",
        f"Flags: {flag}",
        f"No. Variables: {len(variables)}",
        f"No. Points: {len(rows)}",
        "Variables:",
    ]
    for idx, (name, vtype) in enumerate(variables):
        lines.append(f"\t{idx}\t{name}\t{vtype}")
    lines.append("Binary:")
    header = ("\n".join(lines) + "\n").encode("ascii")

    payload = bytearray()
    for row in rows:
        for val in row:
            if is_complex:
                c = complex(val)
                payload.extend(struct.pack("=2d", c.real, c.imag))
            else:
                payload.extend(struct.pack("=d", float(val)))
    return header + bytes(payload)


def _build_ascii_raw(
    title: str,
    plotname: str,
    is_complex: bool,
    variables: list[tuple[str, str]],
    rows: list[list[float | complex]],
) -> bytes:
    flag = "complex" if is_complex else "real"
    lines = [
        f"Title: {title}",
        "Date: Fri Nov 27 05:55:00 2026",
        f"Plotname: {plotname}",
        f"Flags: {flag}",
        f"No. Variables: {len(variables)}",
        f"No. Points: {len(rows)}",
        "Variables:",
    ]
    for idx, (name, vtype) in enumerate(variables):
        lines.append(f"\t{idx}\t{name}\t{vtype}")
    lines.append("Values:")
    for p_idx, row in enumerate(rows):
        for v_idx, val in enumerate(row):
            if is_complex:
                c = complex(val)
                tok = f"{c.real:.12e},{c.imag:.12e}"
            else:
                tok = f"{float(val):.12e}"
            if v_idx == 0:
                lines.append(f" {p_idx}\t{tok}")
            else:
                lines.append(f"\t{tok}")
        lines.append("")
    return ("\n".join(lines) + "\n").encode("ascii")


class RawParserTests(unittest.TestCase):
    def test_parse_binary_real_plot(self) -> None:
        raw = _build_binary_raw(
            "Inverter DC",
            "DC transfer characteristic",
            False,
            [("v-sweep", "voltage"), ("v(out)", "voltage")],
            [[0.0, 1.8], [0.9, 0.9], [1.8, 0.0]],
        )
        plots = parse_raw_bytes(raw)
        self.assertEqual(len(plots), 1)
        plot = plots[0]
        self.assertFalse(plot.is_complex)
        self.assertEqual(plot.n_points, 3)
        self.assertEqual(extract_real_vector(plot, "v-sweep"), [0.0, 0.9, 1.8])
        self.assertAlmostEqual(extract_real_vector(plot, "V(OUT)")[1], 0.9)

    def test_parse_binary_complex_plot(self) -> None:
        raw = _build_binary_raw(
            "AC Sweep",
            "AC Analysis",
            True,
            [("frequency", "frequency"), ("v(out)", "voltage")],
            [[100.0 + 0j, 10.0 - 1.0j], [1000.0 + 0j, 5.0 - 5.0j]],
        )
        plots = parse_raw_bytes(raw)
        self.assertEqual(len(plots), 1)
        plot = plots[0]
        self.assertTrue(plot.is_complex)
        freqs = extract_real_vector(plot, "frequency")
        vout = extract_complex_vector(plot, "v(out)")
        self.assertEqual(freqs, [100.0, 1000.0])
        self.assertEqual(vout[1], complex(5.0, -5.0))

    def test_parse_ascii_real_and_complex_multiplot_file(self) -> None:
        p1 = _build_ascii_raw(
            "DC Run",
            "DC transfer characteristic",
            False,
            [("v(in)", "voltage"), ("v(out)", "voltage")],
            [[0.0, 1.8], [1.8, 0.0]],
        )
        p2 = _build_ascii_raw(
            "AC Run",
            "AC Analysis",
            True,
            [("frequency", "frequency"), ("v(out)", "voltage")],
            [[1e3 + 0j, 1.0 - 0.5j], [1e6 + 0j, 0.1 - 0.2j]],
        )
        with tempfile.TemporaryDirectory() as tmp:
            raw_path = Path(tmp) / "multi.raw"
            raw_path.write_bytes(p1 + p2)
            plots = parse_raw_file(raw_path)

        self.assertEqual(len(plots), 2)
        self.assertFalse(plots[0].is_complex)
        self.assertTrue(plots[1].is_complex)
        self.assertEqual(extract_real_vector(plots[0], "v(out)"), [1.8, 0.0])
        self.assertAlmostEqual(extract_complex_vector(plots[1], "v(out)")[0].imag, -0.5)

    def test_truncated_binary_raises(self) -> None:
        raw = _build_binary_raw(
            "Broken",
            "DC",
            False,
            [("v(in)", "voltage"), ("v(out)", "voltage")],
            [[0.0, 1.8], [1.8, 0.0]],
        )
        with self.assertRaises(RawParseError):
            parse_raw_bytes(raw[:-4])


if __name__ == "__main__":
    unittest.main()

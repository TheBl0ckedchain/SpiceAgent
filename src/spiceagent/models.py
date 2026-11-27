"""Structured data models for SpiceAgent simulation outputs and metrics."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


def _serialize_value(value: Any) -> Any:
    if isinstance(value, complex):
        return {"real": value.real, "imag": value.imag}
    if isinstance(value, list):
        return [_serialize_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _serialize_value(v) for k, v in value.items()}
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return value


def downsample_indices(n_points: int, max_points: int | None) -> list[int] | None:
    """Evenly spaced sample indices spanning the full trace (first and last kept).

    Returns None when no downsampling is needed.
    """
    if max_points is None:
        return None
    max_points = int(max_points)
    if max_points >= n_points:
        return None
    if max_points <= 0:
        return []
    if max_points == 1:
        return [0]
    step = (n_points - 1) / (max_points - 1)
    return sorted({int(round(i * step)) for i in range(max_points)})


@dataclass
class RawVariable:
    """Metadata for one trace variable in an ngspice .raw plot."""

    index: int
    name: str
    var_type: str


@dataclass
class RawPlot:
    """One simulation plot parsed from an ngspice .raw file."""

    title: str
    date: str
    plotname: str
    flags: list[str]
    variables: list[RawVariable]
    n_points: int
    data: dict[str, list[float | complex]] = field(default_factory=dict)

    @property
    def is_complex(self) -> bool:
        return "complex" in [flag.lower() for flag in self.flags]

    def get_variable(self, name: str) -> list[float | complex]:
        """Look up trace data case-insensitively by variable name."""
        if name in self.data:
            return self.data[name]
        lowered = name.lower()
        for key, values in self.data.items():
            if key.lower() == lowered:
                return values
        available = ", ".join(self.data.keys())
        raise KeyError(f"Variable {name!r} not found in plot. Available: {available}")

    def to_dict(self, include_data: bool = True, max_points: int | None = None) -> dict[str, Any]:
        serialized_data: dict[str, Any] = {}
        indices = downsample_indices(self.n_points, max_points)
        if include_data:
            for name, values in self.data.items():
                picked = values if indices is None else [values[i] for i in indices if i < len(values)]
                serialized_data[name] = _serialize_value(picked)
        return {
            "title": self.title,
            "date": self.date,
            "plotname": self.plotname,
            "flags": self.flags,
            "is_complex": self.is_complex,
            "n_points": self.n_points,
            "variables": [asdict(v) for v in self.variables],
            "returned_points": (self.n_points if indices is None else len(indices)) if include_data else 0,
            "downsampled": include_data and indices is not None,
            "data": serialized_data if include_data else None,
        }


@dataclass
class SimulationResult:
    """Result from a single headless ngspice batch simulation."""

    success: bool
    returncode: int
    netlist_path: str
    raw_path: str | None
    stdout: str
    stderr: str
    log: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    plots: list[RawPlot] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    timed_out: bool = False

    def to_dict(self, include_data: bool = True, max_points: int | None = None) -> dict[str, Any]:
        return {
            "success": self.success,
            "returncode": self.returncode,
            "netlist_path": self.netlist_path,
            "raw_path": self.raw_path,
            "elapsed_seconds": round(self.elapsed_seconds, 4),
            "timed_out": self.timed_out,
            "errors": self.errors,
            "warnings": self.warnings,
            "log": self.log,
            "plots": [p.to_dict(include_data=include_data, max_points=max_points) for p in self.plots],
        }


@dataclass
class InverterMetrics:
    """DC voltage transfer characteristic figures of merit for a CMOS inverter."""

    vdd: float
    v_m: float
    v_oh: float
    v_ol: float
    v_ih: float | None
    v_il: float | None
    nm_h: float | None
    nm_l: float | None
    max_dc_gain: float
    target_v_m_error: float | None = None
    max_dc_gain_resolved: bool | None = None
    dc_step: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AcMetrics:
    """Small-signal AC figures of merit."""

    dc_gain_linear: float
    dc_gain_db: float
    peak_gain_db: float
    f_3db_hz: float | None
    unity_gain_freq_hz: float | None
    phase_margin_deg: float | None
    inverting: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CurrentMirrorMetrics:
    """DC current mirror accuracy, compliance, and output resistance metrics."""

    i_ref: float
    expected_ratio: float
    i_out_nominal: float
    actual_ratio: float
    ratio_error_pct: float
    v_out_min_compliance: float | None
    compliance_tolerance_pct: float
    output_resistance_ohm: float | None
    v_out_max_compliance: float | None = None
    v_out_nominal: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SweepPoint:
    """Single point evaluated in a parameter sweep."""

    index: int
    parameters: dict[str, float]
    success: bool
    metrics: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    raw_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "parameters": self.parameters,
            "success": self.success,
            "metrics": _serialize_value(self.metrics),
            "errors": self.errors,
            "raw_path": self.raw_path,
        }


@dataclass
class SweepResult:
    """Aggregated result across all points of a parameter sweep."""

    total_points: int
    succeeded_points: int
    failed_points: int
    points: list[SweepPoint] = field(default_factory=list)
    best_point: SweepPoint | None = None
    best_point_criterion: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_points": self.total_points,
            "succeeded_points": self.succeeded_points,
            "failed_points": self.failed_points,
            "best_point_criterion": self.best_point_criterion,
            "best_point": self.best_point.to_dict() if self.best_point else None,
            "points": [p.to_dict() for p in self.points],
        }

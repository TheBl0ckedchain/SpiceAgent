"""Keep tool responses within an MCP client's output budget without losing results.

MCP clients cap tool output (Claude Code: ~25k tokens by default). Large sweeps and long
waveforms are therefore compacted, and when that is not enough, evenly subsampled. The
complete result is always written to disk first and its path is returned, so nothing is lost.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

DEFAULT_MAX_RESPONSE_CHARS = 40_000
DETAIL_LEVELS = ("auto", "full", "compact")


def json_size(payload: Any) -> int:
    return len(json.dumps(payload, separators=(",", ":")))


def round_sig(value: Any, digits: int = 7) -> Any:
    """Round floats (recursively) to `digits` significant digits."""
    if isinstance(value, float):
        if value == 0.0 or not math.isfinite(value):
            return value
        return float(f"{value:.{digits}g}")
    if isinstance(value, list):
        return [round_sig(v, digits) for v in value]
    if isinstance(value, dict):
        return {k: round_sig(v, digits) for k, v in value.items()}
    return value


def _filter_fields(metrics: dict[str, Any], fields: list[str] | None) -> dict[str, Any]:
    if not fields:
        return metrics
    wanted = {f.lower() for f in fields}
    return {k: v for k, v in metrics.items() if k.lower() in wanted}


def _is_sweep(obj: Any) -> bool:
    return isinstance(obj, dict) and isinstance(obj.get("points"), list) and "total_points" in obj


def _compact_sweep(sweep: dict[str, Any], fields: list[str] | None) -> dict[str, Any]:
    out = {k: v for k, v in sweep.items() if k not in ("points", "best_point")}
    points = []
    for point in sweep["points"]:
        row: dict[str, Any] = {
            "index": point["index"],
            "parameters": point["parameters"],
            "success": point["success"],
            "metrics": round_sig(_filter_fields(point.get("metrics") or {}, fields)),
        }
        if point.get("errors"):
            row["errors"] = point["errors"]
        points.append(row)
    best = sweep.get("best_point")
    out["best_point"] = {"index": best["index"], "parameters": best["parameters"]} if best else None
    out["points"] = points
    out["detail"] = "compact"
    return out


def _subsample_sweep(sweep: dict[str, Any], keep: int) -> dict[str, Any]:
    points = sweep["points"]
    total = len(points)
    if keep >= total:
        return sweep
    keep = max(keep, 2)
    step = (total - 1) / (keep - 1)
    indices = {int(round(i * step)) for i in range(keep)}
    best = sweep.get("best_point")
    if best is not None:
        indices.add(int(best["index"]))
    failed = [p["index"] for p in points if not p.get("success")]
    indices.update(failed[:5])  # always surface a few failures
    out = dict(sweep)
    out["points"] = [p for p in points if p["index"] in indices]
    out["points_truncated"] = {
        "returned": len(out["points"]),
        "total": total,
        "note": "Evenly spaced subset (plus best and failed points); see full_result_path for all points.",
    }
    return out


def fit_sweep_payload(
    payload: dict[str, Any],
    *,
    result_path: Path,
    detail: str = "auto",
    fields: list[str] | None = None,
    budget: int = DEFAULT_MAX_RESPONSE_CHARS,
) -> dict[str, Any]:
    """Apply `detail`/`fields` to every sweep inside `payload` and enforce the size budget.

    The full, unmodified payload is written to `result_path` first.
    """
    detail = (detail or "auto").lower()
    if detail not in DETAIL_LEVELS:
        raise ValueError(f"detail must be one of {DETAIL_LEVELS}, got {detail!r}.")
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps(payload), encoding="utf-8")

    def transform(fn: Any) -> dict[str, Any]:
        if _is_sweep(payload):
            return fn(payload)
        return {k: (fn(v) if _is_sweep(v) else v) for k, v in payload.items()}

    out = payload
    if fields and detail == "full":
        out = transform(
            lambda s: {**s, "points": [{**p, "metrics": _filter_fields(p.get("metrics") or {}, fields)} for p in s["points"]]}
        )
    if detail == "compact" or (detail == "auto" and (fields or json_size(out) > budget)):
        out = transform(lambda s: _compact_sweep(s, fields))
    if detail != "full":
        size = json_size(out)
        if size > budget:
            sweeps = [out] if _is_sweep(out) else [v for v in out.values() if _is_sweep(v)]
            total = max((len(s["points"]) for s in sweeps), default=0)
            keep = max(2, int(total * budget / size * 0.85))
            while True:
                candidate = (
                    _subsample_sweep(out, keep)
                    if _is_sweep(out)
                    else {k: (_subsample_sweep(v, keep) if _is_sweep(v) else v) for k, v in out.items()}
                )
                if json_size(candidate) <= budget or keep <= 2:
                    out = candidate
                    break
                keep = max(2, int(keep * 0.7))
    out = dict(out)
    out["full_result_path"] = str(result_path)
    return out

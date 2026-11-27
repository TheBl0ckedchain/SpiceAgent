"""Multi-point parameter sweep orchestration and CMOS sizing flows."""

from __future__ import annotations

import math
import tempfile
from pathlib import Path
from typing import Any

from spiceagent.metrics import (
    extract_ac_metrics,
    extract_inverter_metrics,
    extract_mirror_metrics,
)
from spiceagent.models import RawPlot, SweepPoint, SweepResult
from spiceagent.netlist import expand_sweep_grid, parse_spice_value
from spiceagent.raw_parser import extract_complex_vector, extract_real_vector
from spiceagent.runner import run_netlist
from spiceagent.testbenches import (
    build_current_mirror_netlist,
    build_inverter_ac_netlist,
    build_inverter_dc_netlist,
)


def _pick_plot(plots: list[RawPlot], *, want_complex: bool | None = None) -> RawPlot:
    if not plots:
        raise ValueError("Simulation produced no .raw plots.")
    if want_complex is None:
        return plots[0]
    for plot in plots:
        if plot.is_complex == want_complex:
            return plot
    return plots[0]


def _resolve_var(plot: RawPlot, preferred: str | None, candidates: tuple[str, ...]) -> str:
    names = [v.name for v in plot.variables]
    lower_map = {n.lower(): n for n in names}
    if preferred and preferred.lower() in lower_map:
        return lower_map[preferred.lower()]
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    raise KeyError(f"Could not find variable {preferred or candidates} in {names}")


def _extract_raw_summary(plot: RawPlot) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "plotname": plot.plotname,
        "n_points": plot.n_points,
        "is_complex": plot.is_complex,
        "variables": {},
    }
    for var in plot.variables:
        vals = plot.data[var.name]
        if plot.is_complex:
            mags = [abs(v) for v in vals]
            summary["variables"][var.name] = {
                "type": var.var_type,
                "min_mag": min(mags) if mags else None,
                "max_mag": max(mags) if mags else None,
            }
        else:
            reals = [float(v.real if isinstance(v, complex) else v) for v in vals]
            summary["variables"][var.name] = {
                "type": var.var_type,
                "min": min(reals) if reals else None,
                "max": max(reals) if reals else None,
                "first": reals[0] if reals else None,
                "last": reals[-1] if reals else None,
            }
    return summary


def _compute_point_metrics(
    plots: list[RawPlot],
    analysis: str,
    metric_config: dict[str, Any],
    point_params: dict[str, float],
) -> dict[str, Any]:
    kind = analysis.lower().strip()
    if kind == "raw_summary":
        return {"plots": [_extract_raw_summary(p) for p in plots]}

    if kind == "inverter_dc":
        plot = _pick_plot(plots, want_complex=False)
        vin_name = _resolve_var(plot, metric_config.get("vin_var"), ("v(in)", "v-sweep", "in"))
        vout_name = _resolve_var(plot, metric_config.get("vout_var"), ("v(out)", "out"))
        vin = extract_real_vector(plot, vin_name)
        vout = extract_real_vector(plot, vout_name)
        vdd = metric_config.get("vdd")
        if vdd is None and "vdd" in point_params:
            vdd = point_params["vdd"]
        target_v_m = metric_config.get("target_v_m")
        if target_v_m is None and vdd is not None:
            target_v_m = float(vdd) / 2.0
        metrics = extract_inverter_metrics(vin, vout, vdd=vdd, target_v_m=target_v_m)
        return metrics.to_dict()

    if kind == "ac":
        plot = _pick_plot(plots, want_complex=True)
        freq_name = _resolve_var(plot, metric_config.get("freq_var"), ("frequency", "freq"))
        vout_name = _resolve_var(plot, metric_config.get("vout_var"), ("v(out)", "out"))
        freq_hz = extract_real_vector(plot, freq_name)
        vout = extract_complex_vector(plot, vout_name)
        vin_var = metric_config.get("vin_var")
        vin = None
        if vin_var:
            resolved_vin = _resolve_var(plot, vin_var, ("v(in)", "in"))
            vin = extract_complex_vector(plot, resolved_vin)
        return extract_ac_metrics(freq_hz, vout, vin=vin).to_dict()

    if kind == "current_mirror":
        plot = _pick_plot(plots, want_complex=False)
        vout_name = _resolve_var(plot, metric_config.get("vout_var"), ("v(out)", "v-sweep", "out"))
        iout_name = _resolve_var(
            plot, metric_config.get("iout_var"), ("i(vmeas)", "vmeas#branch", "i(vout)", "vout#branch")
        )
        vout = extract_real_vector(plot, vout_name)
        iout = extract_real_vector(plot, iout_name)
        # Ensure positive sign if branch current convention is negative
        if iout and max(iout) <= 0.0 and min(iout) < 0.0:
            iout = [-val for val in iout]
        i_ref = float(
            metric_config.get("i_ref")
            or point_params.get("iref")
            or point_params.get("i_ref")
            or 20e-6
        )
        expected_ratio = float(metric_config.get("expected_ratio", 1.0))
        if (
            "expected_ratio" not in metric_config
            and "w_out" in point_params
            and "w_ref" in point_params
            and point_params["w_ref"] > 0
        ):
            l_ref = point_params.get("l_ref", 1.0)
            l_out = point_params.get("l_out", l_ref)
            if l_out > 0:
                expected_ratio = (point_params["w_out"] / l_out) / (point_params["w_ref"] / l_ref)

        nominal_vout = metric_config.get("nominal_vout")
        tol_pct = float(metric_config.get("compliance_tolerance_pct", 5.0))
        polarity = str(metric_config.get("polarity", "nmos"))
        return extract_mirror_metrics(
            vout,
            iout,
            i_ref=i_ref,
            expected_ratio=expected_ratio,
            nominal_vout=nominal_vout,
            compliance_tolerance_pct=tol_pct,
            polarity=polarity,
        ).to_dict()

    raise ValueError(f"Unsupported sweep analysis mode: {analysis!r}")


def _select_best_point(points: list[SweepPoint], analysis: str) -> SweepPoint | None:
    valid = [p for p in points if p.success]
    if not valid:
        return None
    kind = analysis.lower().strip()
    if kind == "inverter_dc":
        with_err = [p for p in valid if p.metrics.get("target_v_m_error") is not None]
        if with_err:
            return min(with_err, key=lambda p: float(p.metrics["target_v_m_error"]))
        return max(valid, key=lambda p: float(p.metrics.get("max_dc_gain", 0.0)))
    if kind == "current_mirror":
        return min(valid, key=lambda p: abs(float(p.metrics.get("ratio_error_pct", math.inf))))
    if kind == "ac":
        return max(valid, key=lambda p: float(p.metrics.get("dc_gain_db", -math.inf)))
    return valid[0]


def run_parameter_sweep(
    netlist_text: str,
    parameters: dict[str, Any],
    *,
    base_parameters: dict[str, float | str] | None = None,
    analysis: str = "raw_summary",
    metric_config: dict[str, Any] | None = None,
    workdir: str | Path | None = None,
    timeout: float = 30.0,
    ngspice_bin: str | None = None,
) -> SweepResult:
    """Execute a multi-point parameter sweep and extract structured metrics per point."""
    grid = expand_sweep_grid(parameters)
    cfg = dict(metric_config or {})
    root_dir = Path(tempfile.mkdtemp(prefix="spiceagent_sweep_")) if workdir is None else Path(workdir).resolve()
    root_dir.mkdir(parents=True, exist_ok=True)

    fixed_params: dict[str, float] = {}
    if base_parameters:
        fixed_params = {k: parse_spice_value(v) for k, v in base_parameters.items()}

    sweep_points: list[SweepPoint] = []
    for idx, combo in enumerate(grid):
        merged_params = {**fixed_params, **combo}
        point_dir = root_dir / f"point_{idx:04d}"
        sim = run_netlist(
            netlist_text,
            parameters=merged_params,
            workdir=point_dir,
            filename=f"sweep_{idx:04d}.cir",
            timeout=timeout,
            ngspice_bin=ngspice_bin,
        )

        errors = list(sim.errors)
        point_metrics: dict[str, Any] = {}
        ok = sim.success

        if sim.success and sim.plots:
            try:
                point_metrics = _compute_point_metrics(sim.plots, analysis, cfg, merged_params)
            except Exception as exc:
                ok = False
                errors.append(f"Metric extraction failed: {exc}")
        elif sim.success and not sim.plots:
            ok = False
            errors.append("Simulation succeeded without producing .raw plot data.")

        sweep_points.append(
            SweepPoint(
                index=idx,
                parameters=combo,
                success=ok,
                metrics=point_metrics,
                errors=errors,
                raw_path=sim.raw_path,
            )
        )

    succeeded = sum(1 for p in sweep_points if p.success)
    failed = len(sweep_points) - succeeded
    best = _select_best_point(sweep_points, analysis)

    return SweepResult(
        total_points=len(sweep_points),
        succeeded_points=succeeded,
        failed_points=failed,
        points=sweep_points,
        best_point=best,
    )


def analyze_cmos_inverter(
    *,
    wn: float | str = "1u",
    wp: float | str = "2.4u",
    ln: float | str = "180n",
    lp: float | str = "180n",
    vdd: float = 1.8,
    cload: float | str = "10f",
    dc_step: float = 0.01,
    sweep: dict[str, Any] | None = None,
    target_v_m: float | None = None,
    include_ac: bool = False,
    ac_stop_hz: float = 1e11,
    model_card: str | None = None,
    include_path: str | None = None,
    workdir: str | Path | None = None,
    timeout: float = 30.0,
    ngspice_bin: str | None = None,
) -> dict[str, Any]:
    """Run CMOS inverter DC VTC characterization/sizing and optional AC bandwidth extraction."""
    root_dir = Path(tempfile.mkdtemp(prefix="spiceagent_inv_")) if workdir is None else Path(workdir).resolve()
    root_dir.mkdir(parents=True, exist_ok=True)

    dc_netlist = build_inverter_dc_netlist(
        wn=wn,
        wp=wp,
        ln=ln,
        lp=lp,
        vdd=vdd,
        cload=cload,
        dc_step=dc_step,
        model_card=model_card,
        include_path=include_path,
    )
    resolved_target = (vdd / 2.0) if target_v_m is None else float(target_v_m)
    base_params = {
        "wn": parse_spice_value(wn),
        "wp": parse_spice_value(wp),
        "l_n": parse_spice_value(ln),
        "l_p": parse_spice_value(lp),
        "vdd": float(vdd),
        "cload": parse_spice_value(cload),
    }

    # Map user-friendly 'ln'/'lp' sweep keys to ngspice-safe 'l_n'/'l_p'
    mapped_sweep = dict(sweep or {"wp": [base_params["wp"]]})
    if "ln" in mapped_sweep and "l_n" not in mapped_sweep:
        mapped_sweep["l_n"] = mapped_sweep.pop("ln")
    if "lp" in mapped_sweep and "l_p" not in mapped_sweep:
        mapped_sweep["l_p"] = mapped_sweep.pop("lp")

    dc_result = run_parameter_sweep(
        dc_netlist,
        mapped_sweep,
        base_parameters=base_params,
        analysis="inverter_dc",
        metric_config={"vdd": float(vdd), "target_v_m": resolved_target},
        workdir=root_dir / "dc",
        timeout=timeout,
        ngspice_bin=ngspice_bin,
    )

    response: dict[str, Any] = {
        "target_v_m": resolved_target,
        "dc_sweep": dc_result.to_dict(),
    }

    if include_ac and dc_result.best_point is not None:
        best_params = {**base_params, **dc_result.best_point.parameters}
        v_m_bias = dc_result.best_point.metrics.get("v_m", vdd / 2.0)
        ac_netlist = build_inverter_ac_netlist(
            wn=best_params["wn"],
            wp=best_params["wp"],
            ln=best_params["l_n"],
            lp=best_params["l_p"],
            vdd=float(best_params["vdd"]),
            vin_bias=float(v_m_bias),
            cload=best_params["cload"],
            ac_stop_hz=ac_stop_hz,
            model_card=model_card,
            include_path=include_path,
        )
        ac_sim = run_netlist(
            ac_netlist,
            workdir=root_dir / "ac",
            filename="inverter_ac.cir",
            timeout=timeout,
            ngspice_bin=ngspice_bin,
        )
        ac_payload: dict[str, Any] = {
            "success": ac_sim.success,
            "vin_bias": float(v_m_bias),
            "errors": ac_sim.errors,
            "raw_path": ac_sim.raw_path,
        }
        if ac_sim.success and ac_sim.plots:
            ac_plot = _pick_plot(ac_sim.plots, want_complex=True)
            freq_name = _resolve_var(ac_plot, None, ("frequency", "freq"))
            vout_name = _resolve_var(ac_plot, None, ("v(out)", "out"))
            ac_metrics = extract_ac_metrics(
                extract_real_vector(ac_plot, freq_name),
                extract_complex_vector(ac_plot, vout_name),
            )
            ac_payload["metrics"] = ac_metrics.to_dict()
        response["ac_analysis"] = ac_payload

    return response


def analyze_current_mirror(
    *,
    w_ref: float | str = "2u",
    l_ref: float | str = "500n",
    w_out: float | str = "2u",
    l_out: float | str = "500n",
    iref: float | str = "20u",
    vdd: float = 1.8,
    dc_step: float = 0.01,
    polarity: str = "nmos",
    sweep: dict[str, Any] | None = None,
    expected_ratio: float | None = None,
    nominal_vout: float | None = None,
    compliance_tolerance_pct: float = 5.0,
    model_card: str | None = None,
    include_path: str | None = None,
    workdir: str | Path | None = None,
    timeout: float = 30.0,
    ngspice_bin: str | None = None,
) -> dict[str, Any]:
    """Run CMOS current mirror DC accuracy, compliance, and output resistance analysis."""
    root_dir = Path(tempfile.mkdtemp(prefix="spiceagent_mir_")) if workdir is None else Path(workdir).resolve()
    root_dir.mkdir(parents=True, exist_ok=True)

    mirror_netlist = build_current_mirror_netlist(
        w_ref=w_ref,
        l_ref=l_ref,
        w_out=w_out,
        l_out=l_out,
        iref=iref,
        vdd=vdd,
        dc_step=dc_step,
        polarity=polarity,
        model_card=model_card,
        include_path=include_path,
    )
    base_params = {
        "w_ref": parse_spice_value(w_ref),
        "l_ref": parse_spice_value(l_ref),
        "w_out": parse_spice_value(w_out),
        "l_out": parse_spice_value(l_out),
        "iref": parse_spice_value(iref),
        "vdd": float(vdd),
    }

    metric_cfg: dict[str, Any] = {
        "compliance_tolerance_pct": float(compliance_tolerance_pct),
        "polarity": polarity.lower().strip(),
    }
    if expected_ratio is not None:
        metric_cfg["expected_ratio"] = float(expected_ratio)
    if nominal_vout is not None:
        metric_cfg["nominal_vout"] = float(nominal_vout)

    sweep_spec = sweep if sweep else {"w_out": [base_params["w_out"]]}
    sweep_res = run_parameter_sweep(
        mirror_netlist,
        sweep_spec,
        base_parameters=base_params,
        analysis="current_mirror",
        metric_config=metric_cfg,
        workdir=root_dir,
        timeout=timeout,
        ngspice_bin=ngspice_bin,
    )
    return {
        "polarity": polarity.lower(),
        "sweep": sweep_res.to_dict(),
    }

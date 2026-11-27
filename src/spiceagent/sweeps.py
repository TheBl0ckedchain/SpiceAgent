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
    sample_trace,
)
from spiceagent.models import RawPlot, SweepPoint, SweepResult
from spiceagent.netlist import expand_sweep_grid, extract_param_values, parse_spice_value
from spiceagent.raw_parser import extract_complex_vector, extract_real_vector
from spiceagent.runner import run_netlist
from spiceagent.testbenches import (
    build_current_mirror_netlist,
    build_inverter_ac_netlist,
    build_inverter_dc_netlist,
)


ANALYSIS_MODES = ("raw_summary", "inverter_dc", "ac", "current_mirror")


def _pick_plot(plots: list[RawPlot], *, want_complex: bool | None = None) -> RawPlot:
    if not plots:
        raise ValueError("Simulation produced no .raw plots.")
    if want_complex is None:
        return plots[0]
    for plot in plots:
        if plot.is_complex == want_complex:
            return plot
    return plots[0]


def _resolve_var(
    plot: RawPlot,
    preferred: str | None,
    candidates: tuple[str, ...],
    *,
    scale_fallback: bool = False,
) -> str:
    """Resolve a trace name case-insensitively.

    An explicitly requested name must exist. Otherwise the candidates are tried in order,
    and with `scale_fallback` the plot's scale (first) variable is used as a last resort.
    """
    names = [v.name for v in plot.variables]
    lower_map = {n.lower(): n for n in names}
    if preferred:
        if preferred.lower() in lower_map:
            return lower_map[preferred.lower()]
        raise KeyError(f"Variable {preferred!r} not found in plot; available: {names}")
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    if scale_fallback and names:
        return names[0]
    raise KeyError(f"Could not find any of {list(candidates)} in plot; available: {names}")


def _as_float_list(value: Any, label: str) -> list[float]:
    items = value if isinstance(value, (list, tuple)) else [value]
    if not items:
        raise ValueError(f"'{label}' must not be empty.")
    return [parse_spice_value(v) for v in items]


def sample_plot(plot: RawPlot, at: Any, x_var: str | None = None) -> dict[str, Any]:
    """Interpolate every trace of `plot` at the given x value(s) of its scale variable.

    The scale variable defaults to the plot's first variable (sweep / time / frequency).
    Real traces return values; complex traces return magnitude, dB, and phase (deg).
    Points outside the swept range are reported as None.
    """
    xs_at = _as_float_list(at, "sample_at")
    if not plot.variables:
        raise ValueError("Plot has no variables to sample.")
    scale_name = _resolve_var(plot, x_var, (plot.variables[0].name,))
    scale = extract_real_vector(plot, scale_name)
    samples: list[dict[str, Any]] = []
    for x in xs_at:
        row: dict[str, Any] = {"at": x}
        for var in plot.variables:
            if var.name == scale_name:
                continue
            if plot.is_complex:
                cvals = extract_complex_vector(plot, var.name)
                re_v = sample_trace(scale, [c.real for c in cvals], x)
                im_v = sample_trace(scale, [c.imag for c in cvals], x)
                if re_v is None or im_v is None:
                    row[var.name] = None
                    continue
                mag = abs(complex(re_v, im_v))
                row[var.name] = {
                    "mag": mag,
                    "db": 20.0 * math.log10(max(mag, 1e-30)),
                    "phase_deg": math.degrees(math.atan2(im_v, re_v)),
                }
            else:
                row[var.name] = sample_trace(scale, extract_real_vector(plot, var.name), x)
        samples.append(row)
    return {"x_var": scale_name, "samples": samples}


def _extract_raw_summary(plot: RawPlot, metric_config: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = metric_config or {}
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
    if cfg.get("sample_at") is not None and plot.n_points >= 2:
        summary.update(sample_plot(plot, cfg["sample_at"], cfg.get("sample_var")))
    return summary


class _Context:
    """Parameter lookup with precedence: swept/base params > metric_config > netlist .param defaults."""

    def __init__(
        self,
        point_params: dict[str, float],
        metric_config: dict[str, Any],
        netlist_defaults: dict[str, float] | None = None,
    ) -> None:
        self.params = {k.lower(): v for k, v in point_params.items()}
        self.config = metric_config
        self.defaults = netlist_defaults or {}

    def param(self, name: str) -> float | None:
        key = name.lower()
        if key in self.params:
            return float(self.params[key])
        if key in self.defaults:
            return float(self.defaults[key])
        return None

    def lookup(self, *names: str, config_key: str | None = None) -> tuple[float | None, str | None]:
        for name in names:
            if name.lower() in self.params:
                return float(self.params[name.lower()]), f"param:{name}"
        if config_key and self.config.get(config_key) is not None:
            return parse_spice_value(self.config[config_key]), "metric_config"
        for name in names:
            if name.lower() in self.defaults:
                return float(self.defaults[name.lower()]), f"netlist:{name}"
        return None, None


def _compute_point_metrics(
    plots: list[RawPlot],
    analysis: str,
    metric_config: dict[str, Any],
    point_params: dict[str, float],
    netlist_defaults: dict[str, float] | None = None,
) -> dict[str, Any]:
    kind = analysis.lower().strip()
    ctx = _Context(point_params, metric_config, netlist_defaults)

    if kind == "raw_summary":
        return {"plots": [_extract_raw_summary(p, metric_config) for p in plots]}

    if kind == "inverter_dc":
        plot = _pick_plot(plots, want_complex=False)
        vin_name = _resolve_var(
            plot, metric_config.get("vin_var"), ("v(in)", "v(v-sweep)", "v-sweep", "in"), scale_fallback=True
        )
        vout_name = _resolve_var(plot, metric_config.get("vout_var"), ("v(out)", "out"))
        vin = extract_real_vector(plot, vin_name)
        vout = extract_real_vector(plot, vout_name)
        vdd, _ = ctx.lookup("vdd", config_key="vdd")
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
        vout_name = _resolve_var(
            plot, metric_config.get("vout_var"), ("v(out)", "v(v-sweep)", "v-sweep", "out"), scale_fallback=True
        )
        iout_name = _resolve_var(
            plot, metric_config.get("iout_var"), ("i(vmeas)", "vmeas#branch", "i(vout)", "vout#branch")
        )
        vout = extract_real_vector(plot, vout_name)
        iout = _positive_current(extract_real_vector(plot, iout_name))

        polarity = str(metric_config.get("polarity", "nmos"))
        nominal_vout = metric_config.get("nominal_vout")
        if nominal_vout is not None:
            nominal_vout = parse_spice_value(nominal_vout)

        # Reference current: measured trace > param/config/netlist value > 20 uA fallback.
        i_ref: float | None
        if metric_config.get("iref_var"):
            iref_name = _resolve_var(plot, metric_config["iref_var"], ())
            iref_trace = _positive_current(extract_real_vector(plot, iref_name))
            v_nom_probe = nominal_vout if nominal_vout is not None else _default_nominal(vout, polarity)
            i_ref = sample_trace(vout, iref_trace, v_nom_probe)
            i_ref_source = f"trace:{iref_name}"
        else:
            i_ref, i_ref_source = ctx.lookup("iref", "i_ref", config_key="i_ref")
        if i_ref is None:
            i_ref, i_ref_source = 20e-6, "default"

        expected_ratio, ratio_source = _expected_mirror_ratio(ctx, metric_config)

        result = extract_mirror_metrics(
            vout,
            iout,
            i_ref=i_ref,
            expected_ratio=expected_ratio,
            nominal_vout=nominal_vout,
            compliance_tolerance_pct=float(metric_config.get("compliance_tolerance_pct", 5.0)),
            polarity=polarity,
        ).to_dict()
        result["i_ref_source"] = i_ref_source
        result["expected_ratio_source"] = ratio_source
        if ratio_source == "default":
            result["warning"] = (
                "expected_ratio defaulted to 1.0: no w_out/w_ref parameters found. Set "
                "metric_config.expected_ratio, or expected_ratio_param to the swept ratio parameter."
            )
        if metric_config.get("sample_at") is not None:
            result.update(sample_plot(plot, metric_config["sample_at"], vout_name))
        return result

    raise ValueError(f"Unsupported sweep analysis mode: {analysis!r}")


def _positive_current(values: list[float]) -> list[float]:
    # SPICE branch currents of ammeters are often negative by convention.
    if values and max(values) <= 0.0 and min(values) < 0.0:
        return [-v for v in values]
    return values


def _default_nominal(vout: list[float], polarity: str) -> float:
    lo, hi = min(vout), max(vout)
    frac = 0.25 if polarity.lower().strip() == "pmos" else 0.75
    return lo + frac * (hi - lo)


def _expected_mirror_ratio(ctx: _Context, metric_config: dict[str, Any]) -> tuple[float, str]:
    if metric_config.get("expected_ratio") is not None:
        return parse_spice_value(metric_config["expected_ratio"]), "metric_config"
    ratio_param = metric_config.get("expected_ratio_param")
    if ratio_param:
        value = ctx.param(str(ratio_param))
        if value is None:
            known = sorted(set(ctx.params) | set(ctx.defaults))
            raise ValueError(
                f"expected_ratio_param {ratio_param!r} is not a swept, base, or netlist parameter "
                f"(known: {', '.join(known) or 'none'})."
            )
        return value, f"param:{ratio_param}"
    w_out, w_ref = ctx.param("w_out"), ctx.param("w_ref")
    if w_out is not None and w_ref is not None and w_ref > 0:
        l_ref = ctx.param("l_ref") or 1.0
        l_out = ctx.param("l_out") or l_ref
        if l_out > 0:
            return (w_out / l_out) / (w_ref / l_ref), "w/l"
    return 1.0, "default"


def _select_best_point(points: list[SweepPoint], analysis: str) -> tuple[SweepPoint | None, str | None]:
    """Pick the best sweep point and describe the criterion used."""
    valid = [p for p in points if p.success]
    kind = analysis.lower().strip()
    if not valid:
        return None, None
    if kind == "inverter_dc":
        with_err = [p for p in valid if p.metrics.get("target_v_m_error") is not None]
        if with_err:
            return (
                min(with_err, key=lambda p: float(p.metrics["target_v_m_error"])),
                "min |V_M - target_v_m|",
            )
        return max(valid, key=lambda p: float(p.metrics.get("max_dc_gain", 0.0))), "max DC gain"
    if kind == "current_mirror":
        # Prefer points whose output stays within tolerance somewhere in the sweep
        # (compliance found), then the smallest mirror ratio error, then the widest
        # output swing (lowest V_out,min for NMOS / highest V_out,max for PMOS).
        def mirror_key(p: SweepPoint) -> tuple[int, float, float]:
            m = p.metrics
            v_min = m.get("v_out_min_compliance")
            v_max = m.get("v_out_max_compliance")
            has_compliance = 0 if (v_min is not None or v_max is not None) else 1
            ratio_err = round(abs(float(m.get("ratio_error_pct", math.inf))), 3)
            headroom = float(v_min) if v_min is not None else (-float(v_max) if v_max is not None else math.inf)
            # Rounded so numerically-identical points tie and the first one wins.
            return (has_compliance, ratio_err, round(headroom, 4))

        return (
            min(valid, key=mirror_key),
            "compliance found, then min |ratio_error_pct|, then widest output swing",
        )
    if kind == "ac":
        return max(valid, key=lambda p: float(p.metrics.get("dc_gain_db", -math.inf))), "max DC gain (dB)"
    return None, None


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
    include_base_dir: str | Path | None = None,
) -> SweepResult:
    """Execute a multi-point parameter sweep and extract structured metrics per point.

    Metric context precedence: values swept/fixed as `.param`s (e.g. `vdd`, `iref`)
    override static `metric_config` entries, so swept supplies/biases are honored.
    """
    if analysis.lower().strip() not in ANALYSIS_MODES:
        raise ValueError(f"Unsupported sweep analysis mode: {analysis!r} (expected one of {ANALYSIS_MODES}).")
    grid = expand_sweep_grid(parameters)
    cfg = dict(metric_config or {})
    root_dir = Path(tempfile.mkdtemp(prefix="spiceagent_sweep_")) if workdir is None else Path(workdir).resolve()
    root_dir.mkdir(parents=True, exist_ok=True)

    fixed_params: dict[str, float] = {}
    if base_parameters:
        fixed_params = {k: parse_spice_value(v) for k, v in base_parameters.items()}

    # Numeric `.param` defaults already in the netlist give metric extraction context
    # (e.g. w_ref/l_ref for the expected mirror ratio, vdd) at the lowest precedence.
    netlist_defaults = extract_param_values(netlist_text)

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
            include_base_dir=include_base_dir,
        )

        errors = list(sim.errors)
        point_metrics: dict[str, Any] = {}
        ok = sim.success

        if sim.success and sim.plots:
            try:
                point_metrics = _compute_point_metrics(
                    sim.plots, analysis, cfg, merged_params, netlist_defaults
                )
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
    best, criterion = _select_best_point(sweep_points, analysis)

    return SweepResult(
        total_points=len(sweep_points),
        succeeded_points=succeeded,
        failed_points=failed,
        points=sweep_points,
        best_point=best,
        best_point_criterion=criterion,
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
    vdd_swept = bool(sweep) and "vdd" in sweep
    if target_v_m is not None:
        resolved_target: float | None = float(target_v_m)
        target_rule = "fixed"
    else:
        # Default target follows each point's supply: V_M = vdd / 2.
        resolved_target = None if vdd_swept else float(vdd) / 2.0
        target_rule = "vdd/2"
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
        metric_config={"target_v_m": resolved_target} if target_rule == "fixed" else {},
        workdir=root_dir / "dc",
        timeout=timeout,
        ngspice_bin=ngspice_bin,
    )

    response: dict[str, Any] = {
        "target_v_m": resolved_target,
        "target_v_m_rule": target_rule,
        "dc_sweep": dc_result.to_dict(),
    }

    if include_ac and dc_result.best_point is not None:
        best_params = {**base_params, **dc_result.best_point.parameters}
        v_m_bias = dc_result.best_point.metrics.get("v_m", float(best_params["vdd"]) / 2.0)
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

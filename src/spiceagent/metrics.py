"""Automated DC, AC, and current-mirror metrics extraction from .raw waveforms."""

from __future__ import annotations

import math
from typing import Sequence

from spiceagent.models import AcMetrics, CurrentMirrorMetrics, InverterMetrics


HALF_POWER_DB = 10.0 * math.log10(2.0)  # 3.0103 dB


def _sort_paired(xs: Sequence[float], ys: Sequence[float]) -> tuple[list[float], list[float]]:
    if len(xs) != len(ys):
        raise ValueError(f"Vector length mismatch: {len(xs)} vs {len(ys)}")
    if len(xs) < 2:
        raise ValueError("At least 2 waveform points are required for metrics extraction.")
    paired = sorted(zip(xs, ys), key=lambda pair: pair[0])
    return [p[0] for p in paired], [p[1] for p in paired]


def _interpolate_y_at_x(xs: Sequence[float], ys: Sequence[float], target_x: float) -> float:
    if target_x <= xs[0]:
        return float(ys[0])
    if target_x >= xs[-1]:
        return float(ys[-1])
    for i in range(len(xs) - 1):
        x0, x1 = xs[i], xs[i + 1]
        if x0 <= target_x <= x1:
            if x1 == x0:
                return float(ys[i])
            frac = (target_x - x0) / (x1 - x0)
            return float(ys[i] + frac * (ys[i + 1] - ys[i]))
    return float(ys[-1])


def _find_crossings(xs: Sequence[float], ys: Sequence[float], target_y: float = 0.0) -> list[float]:
    """Find all linearly interpolated x positions where y(x) == target_y."""
    crossings: list[float] = []
    diffs = [y - target_y for y in ys]

    for i in range(len(xs) - 1):
        d0, d1 = diffs[i], diffs[i + 1]
        x0, x1 = xs[i], xs[i + 1]
        if d0 == 0.0:
            if not crossings or abs(crossings[-1] - x0) > 1e-15:
                crossings.append(float(x0))
            continue
        if (d0 < 0.0 < d1) or (d0 > 0.0 > d1):
            frac = -d0 / (d1 - d0)
            crossings.append(float(x0 + frac * (x1 - x0)))

    if diffs[-1] == 0.0 and (not crossings or abs(crossings[-1] - xs[-1]) > 1e-15):
        crossings.append(float(xs[-1]))
    return crossings


def _finite_difference(xs: Sequence[float], ys: Sequence[float]) -> list[float]:
    n = len(xs)
    slopes: list[float] = []
    for i in range(n):
        if i == 0:
            dx = xs[1] - xs[0]
            dy = ys[1] - ys[0]
        elif i == n - 1:
            dx = xs[-1] - xs[-2]
            dy = ys[-1] - ys[-2]
        else:
            dx = xs[i + 1] - xs[i - 1]
            dy = ys[i + 1] - ys[i - 1]
        slopes.append(dy / dx if abs(dx) > 1e-18 else 0.0)
    return slopes


def extract_inverter_metrics(
    vin: Sequence[float],
    vout: Sequence[float],
    *,
    vdd: float | None = None,
    target_v_m: float | None = None,
) -> InverterMetrics:
    """Extract V_M, V_IL, V_IH, noise margins, and max DC gain from an inverter VTC."""
    xs, ys = _sort_paired(vin, vout)
    resolved_vdd = float(vdd) if vdd is not None else float(max(xs))
    v_oh = float(max(ys))
    v_ol = float(min(ys))

    # Switching threshold V_M where V_out == V_in
    vtc_diff = [y - x for x, y in zip(xs, ys)]
    vm_crossings = _find_crossings(xs, vtc_diff, 0.0)
    if not vm_crossings:
        raise ValueError("Could not locate inverter switching threshold V_M (V_out == V_in).")
    v_m = vm_crossings[0]

    slopes = _finite_difference(xs, ys)
    max_dc_gain = float(max(-s for s in slopes))
    # The peak-gain region of a high-gain VTC is only ~vdd/gain wide. If fewer than three
    # samples sit near the peak, the finite-difference gain is limited by the sweep step.
    near_peak = sum(1 for s in slopes if -s >= 0.9 * max_dc_gain)
    gain_resolved = near_peak >= 3

    # Unity-slope points where dV_out/dV_in == -1
    unity_crossings = _find_crossings(xs, slopes, -1.0)
    v_il: float | None = None
    v_ih: float | None = None

    if len(unity_crossings) >= 2:
        below_vm = [x for x in unity_crossings if x <= v_m]
        above_vm = [x for x in unity_crossings if x >= v_m]
        v_il = below_vm[0] if below_vm else unity_crossings[0]
        v_ih = above_vm[-1] if above_vm else unity_crossings[-1]
    elif len(unity_crossings) == 1:
        if unity_crossings[0] <= v_m:
            v_il = unity_crossings[0]
        else:
            v_ih = unity_crossings[0]

    nm_h = float(v_oh - v_ih) if v_ih is not None else None
    nm_l = float(v_il - v_ol) if v_il is not None else None

    target_err = abs(v_m - target_v_m) if target_v_m is not None else None

    return InverterMetrics(
        vdd=resolved_vdd,
        v_m=v_m,
        v_oh=v_oh,
        v_ol=v_ol,
        v_ih=v_ih,
        v_il=v_il,
        nm_h=nm_h,
        nm_l=nm_l,
        max_dc_gain=max_dc_gain,
        target_v_m_error=target_err,
        max_dc_gain_resolved=gain_resolved,
        dc_step=float(min(b - a for a, b in zip(xs, xs[1:]) if b > a)) if len(xs) > 1 else None,
    )


def peak_inverting_gain(vin: Sequence[float], vout: Sequence[float]) -> tuple[float, bool]:
    """Return (max -dVout/dVin, resolved) where `resolved` means >= 3 samples near the peak."""
    xs, ys = _sort_paired(vin, vout)
    slopes = _finite_difference(xs, ys)
    gain = float(max(-s for s in slopes))
    return gain, sum(1 for s in slopes if -s >= 0.9 * gain) >= 3


def extract_ac_metrics(
    freq_hz: Sequence[float],
    vout: Sequence[complex],
    vin: Sequence[complex] | None = None,
) -> AcMetrics:
    """Extract DC gain, peak gain, -3 dB bandwidth, unity-gain freq, and phase margin."""
    if len(freq_hz) != len(vout):
        raise ValueError(f"Vector length mismatch: {len(freq_hz)} vs {len(vout)}")
    if vin is not None and len(vin) != len(vout):
        raise ValueError(f"Input vector length mismatch: {len(vin)} vs {len(vout)}")
    if len(freq_hz) < 2:
        raise ValueError("At least 2 frequency points are required for AC metrics.")

    if vin is not None:
        tf = [
            vo / vi if abs(vi) > 1e-30 else complex(0.0, 0.0)
            for vo, vi in zip(vout, vin)
        ]
    else:
        tf = list(vout)

    paired = sorted(zip(freq_hz, tf), key=lambda p: p[0])
    freqs = [float(p[0]) for p in paired]
    mags = [abs(p[1]) for p in paired]
    gains_db = [20.0 * math.log10(max(m, 1e-30)) for m in mags]
    # An inverting stage starts near +/-180 deg. Phase margin is defined for the
    # negative-feedback loop, so measure the phase of -H(f) for inverting responses.
    inverting = paired[0][1].real < 0.0
    sign = -1.0 if inverting else 1.0
    phases_deg = [math.degrees(math.atan2(sign * p[1].imag, sign * p[1].real)) for p in paired]

    # Unwrap phase so crossing interpolation is continuous
    unwrapped_phase = [phases_deg[0]]
    for p in phases_deg[1:]:
        prev = unwrapped_phase[-1]
        delta = (p - prev + 180.0) % 360.0 - 180.0
        unwrapped_phase.append(prev + delta)

    dc_gain_linear = float(mags[0])
    dc_gain_db = float(gains_db[0])
    peak_idx = max(range(len(gains_db)), key=lambda i: gains_db[i])
    peak_gain_db = float(gains_db[peak_idx])

    ref_db = dc_gain_db if dc_gain_db >= peak_gain_db - 0.5 else peak_gain_db
    # Half-power point: |H| = |H_ref| / sqrt(2), i.e. -3.0103 dB.
    target_3db = ref_db - HALF_POWER_DB
    search_start = 0 if dc_gain_db >= peak_gain_db - 0.5 else peak_idx

    f_3db_hz: float | None = None
    for i in range(search_start, len(freqs) - 1):
        g0, g1 = gains_db[i], gains_db[i + 1]
        if (g0 >= target_3db > g1) or (g0 == target_3db):
            f_3db_hz = _log_freq_interp(freqs[i], freqs[i + 1], g0, g1, target_3db)
            break

    unity_gain_freq_hz: float | None = None
    phase_margin_deg: float | None = None
    for i in range(len(freqs) - 1):
        g0, g1 = gains_db[i], gains_db[i + 1]
        if (g0 >= 0.0 > g1) or (g0 == 0.0):
            unity_gain_freq_hz = _log_freq_interp(freqs[i], freqs[i + 1], g0, g1, 0.0)
            p0, p1 = unwrapped_phase[i], unwrapped_phase[i + 1]
            if g1 != g0:
                frac = (0.0 - g0) / (g1 - g0)
                phase_at_ft = p0 + frac * (p1 - p0)
            else:
                phase_at_ft = p0
            phase_margin_deg = float(180.0 + phase_at_ft)
            break

    return AcMetrics(
        dc_gain_linear=dc_gain_linear,
        dc_gain_db=dc_gain_db,
        peak_gain_db=peak_gain_db,
        f_3db_hz=f_3db_hz,
        unity_gain_freq_hz=unity_gain_freq_hz,
        phase_margin_deg=phase_margin_deg,
        inverting=inverting,
    )


def _log_freq_interp(f0: float, f1: float, y0: float, y1: float, target_y: float) -> float:
    if y1 == y0:
        return float(f0)
    frac = (target_y - y0) / (y1 - y0)
    if f0 > 0 and f1 > 0:
        log_f = math.log10(f0) + frac * (math.log10(f1) - math.log10(f0))
        return float(10.0 ** log_f)
    return float(f0 + frac * (f1 - f0))


def extract_mirror_metrics(
    vout: Sequence[float],
    iout: Sequence[float],
    *,
    i_ref: float,
    expected_ratio: float = 1.0,
    nominal_vout: float | None = None,
    compliance_tolerance_pct: float = 5.0,
    polarity: str = "nmos",
) -> CurrentMirrorMetrics:
    """Extract mirror ratio error, output compliance voltage, and output resistance."""
    xs, ys = _sort_paired(vout, iout)
    pol = polarity.lower().strip()
    if pol not in ("nmos", "pmos"):
        raise ValueError(f"polarity must be 'nmos' or 'pmos', got {polarity!r}")

    if nominal_vout is not None:
        v_nom = float(nominal_vout)
    elif pol == "pmos":
        v_nom = float(xs[0] + 0.25 * (xs[-1] - xs[0]))
    else:
        v_nom = float(xs[0] + 0.75 * (xs[-1] - xs[0]))

    i_out_nom = _interpolate_y_at_x(xs, ys, v_nom)

    actual_ratio = (i_out_nom / i_ref) if abs(i_ref) > 1e-18 else 0.0
    ratio_error_pct = (
        ((actual_ratio - expected_ratio) / expected_ratio) * 100.0
        if abs(expected_ratio) > 1e-18
        else 0.0
    )

    v_out_min: float | None = None
    v_out_max: float | None = None
    if abs(i_out_nom) > 1e-18:
        tol_frac = compliance_tolerance_pct / 100.0
        rel_errs = [abs(y - i_out_nom) / abs(i_out_nom) for y in ys]
        nom_idx = min(range(len(xs)), key=lambda i: abs(xs[i] - v_nom))

        if rel_errs[nom_idx] <= tol_frac:
            if pol == "nmos":
                v_out_min = float(xs[0])
                for i in range(nom_idx, 0, -1):
                    if rel_errs[i - 1] > tol_frac >= rel_errs[i]:
                        e0, e1 = rel_errs[i - 1], rel_errs[i]
                        frac = (tol_frac - e0) / (e1 - e0) if e1 != e0 else 0.0
                        v_out_min = float(xs[i - 1] + frac * (xs[i] - xs[i - 1]))
                        break
            else:
                v_out_max = float(xs[-1])
                for i in range(nom_idx, len(xs) - 1):
                    if rel_errs[i] <= tol_frac < rel_errs[i + 1]:
                        e0, e1 = rel_errs[i], rel_errs[i + 1]
                        frac = (tol_frac - e0) / (e1 - e0) if e1 != e0 else 0.0
                        v_out_max = float(xs[i] + frac * (xs[i + 1] - xs[i]))
                        break

    # Incremental output resistance r_o = |dI_out / dV_out|^-1 around nominal V_out
    slopes = _finite_difference(xs, ys)
    nom_idx = min(range(len(xs)), key=lambda i: abs(xs[i] - v_nom))
    slope_at_nom = slopes[nom_idx]
    signed_slope = -slope_at_nom if pol == "pmos" else slope_at_nom
    ro_ohm = (1.0 / signed_slope) if abs(signed_slope) > 1e-18 else None

    return CurrentMirrorMetrics(
        i_ref=float(i_ref),
        expected_ratio=float(expected_ratio),
        i_out_nominal=float(i_out_nom),
        actual_ratio=float(actual_ratio),
        ratio_error_pct=float(ratio_error_pct),
        v_out_min_compliance=v_out_min,
        compliance_tolerance_pct=float(compliance_tolerance_pct),
        output_resistance_ohm=ro_ohm,
        v_out_max_compliance=v_out_max,
        v_out_nominal=v_nom,
    )


def sample_trace(xs: Sequence[float], ys: Sequence[float], at: float) -> float | None:
    """Linearly interpolate y at x = `at`; None when `at` lies outside the swept range."""
    sx, sy = _sort_paired(xs, ys)
    span = abs(sx[-1] - sx[0])
    tol = span * 1e-9
    if at < sx[0] - tol or at > sx[-1] + tol:
        return None
    return _interpolate_y_at_x(sx, sy, at)

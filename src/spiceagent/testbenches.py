"""Built-in CMOS inverter and current mirror SPICE testbench templates."""

from __future__ import annotations

from spiceagent.netlist import format_spice_value

DEFAULT_CMOS_MODELS = """\
* Generic Level-1 CMOS models (180nm-class defaults)
.model nch nmos level=1 vto=0.45 kp=180u gamma=0.4 phi=0.7 lambda=0.05
.model pch pmos level=1 vto=-0.45 kp=75u gamma=0.4 phi=0.7 lambda=0.05
"""


def _resolve_model_section(model_card: str | None = None, include_path: str | None = None) -> str:
    sections: list[str] = []
    if include_path:
        sections.append(f'.include "{include_path}"')
    if model_card:
        sections.append(model_card.strip())
    elif not include_path:
        sections.append(DEFAULT_CMOS_MODELS.strip())
    return "\n".join(sections)


def build_inverter_dc_netlist(
    *,
    wn: float | str = "1u",
    wp: float | str = "2.4u",
    ln: float | str = "180n",
    lp: float | str = "180n",
    vdd: float = 1.8,
    cload: float | str = "10f",
    dc_step: float = 0.01,
    nmos_model: str = "nch",
    pmos_model: str = "pch",
    model_card: str | None = None,
    include_path: str | None = None,
    dc_start: float | None = None,
    dc_stop: float | None = None,
) -> str:
    """Build a parameterized CMOS inverter DC voltage-transfer-curve (VTC) netlist.

    Topology: PMOS (source/bulk at vdd) over NMOS (source/bulk at 0), gates at `in`,
    drains at `out`, Cload from `out` to 0. Vin is swept from `dc_start` (default 0) to
    `dc_stop` (default {vdd}, so supply sweeps cover the full VTC) in `dc_step` volts.
    """
    start = "0" if dc_start is None else format_spice_value(dc_start)
    stop = "{vdd}" if dc_stop is None else format_spice_value(dc_stop)
    models = _resolve_model_section(model_card=model_card, include_path=include_path)
    return f"""\
* SpiceAgent Built-in CMOS Inverter DC Testbench
.param wn={format_spice_value(wn)} wp={format_spice_value(wp)} l_n={format_spice_value(ln)} l_p={format_spice_value(lp)} vdd={format_spice_value(vdd)} cload={format_spice_value(cload)}

{models}

Vdd vdd 0 {{vdd}}
Vin in 0 0

Mp out in vdd vdd {pmos_model} w={{wp}} l={{l_p}}
Mn out in 0 0 {nmos_model} w={{wn}} l={{l_n}}
Cload out 0 {{cload}}

.dc Vin {start} {stop} {format_spice_value(dc_step)}
.save v(in) v(out)
.end
"""


def build_inverter_ac_netlist(
    *,
    wn: float | str = "1u",
    wp: float | str = "2.4u",
    ln: float | str = "180n",
    lp: float | str = "180n",
    vdd: float = 1.8,
    vin_bias: float | None = None,
    cload: float | str = "50f",
    ac_points_per_dec: int = 20,
    ac_start_hz: float = 1.0,
    ac_stop_hz: float = 1e11,
    nmos_model: str = "nch",
    pmos_model: str = "pch",
    model_card: str | None = None,
    include_path: str | None = None,
) -> str:
    """Build a parameterized CMOS inverter small-signal AC netlist around `vin_bias`."""
    bias = vdd / 2.0 if vin_bias is None else vin_bias
    models = _resolve_model_section(model_card=model_card, include_path=include_path)
    return f"""\
* SpiceAgent Built-in CMOS Inverter AC Testbench
.param wn={format_spice_value(wn)} wp={format_spice_value(wp)} l_n={format_spice_value(ln)} l_p={format_spice_value(lp)} vdd={format_spice_value(vdd)} vin_bias={format_spice_value(bias)} cload={format_spice_value(cload)}

{models}

Vdd vdd 0 {{vdd}}
Vin in 0 DC {{vin_bias}} AC 1

Mp out in vdd vdd {pmos_model} w={{wp}} l={{l_p}}
Mn out in 0 0 {nmos_model} w={{wn}} l={{l_n}}
Cload out 0 {{cload}}

.ac dec {int(ac_points_per_dec)} {format_spice_value(ac_start_hz)} {format_spice_value(ac_stop_hz)}
.save v(in) v(out)
.end
"""


def build_current_mirror_netlist(
    *,
    w_ref: float | str = "2u",
    l_ref: float | str = "500n",
    w_out: float | str = "2u",
    l_out: float | str = "500n",
    iref: float | str = "20u",
    vdd: float = 1.8,
    dc_step: float = 0.01,
    polarity: str = "nmos",
    nmos_model: str = "nch",
    pmos_model: str = "pch",
    model_card: str | None = None,
    include_path: str | None = None,
) -> str:
    """Build a parameterized NMOS or PMOS current mirror DC compliance testbench."""
    pol = polarity.lower().strip()
    if pol not in ("nmos", "pmos"):
        raise ValueError(f"polarity must be 'nmos' or 'pmos', got {polarity!r}")

    models = _resolve_model_section(model_card=model_card, include_path=include_path)
    if pol == "nmos":
        circuit_body = f"""\
Vdd vdd 0 {{vdd}}
Iref vdd nref {{iref}}
Vout out 0 0

Mref nref nref 0 0 {nmos_model} w={{w_ref}} l={{l_ref}}
Mout out_m nref 0 0 {nmos_model} w={{w_out}} l={{l_out}}
Vmeas out out_m 0
"""
    else:
        circuit_body = f"""\
Vdd vdd 0 {{vdd}}
Iref nref 0 {{iref}}
Vout out 0 0

Mref nref nref vdd vdd {pmos_model} w={{w_ref}} l={{l_ref}}
Mout out_m nref vdd vdd {pmos_model} w={{w_out}} l={{l_out}}
Vmeas out_m out 0
"""

    return f"""\
* SpiceAgent Built-in {pol.upper()} Current Mirror DC Testbench
.param w_ref={format_spice_value(w_ref)} l_ref={format_spice_value(l_ref)} w_out={format_spice_value(w_out)} l_out={format_spice_value(l_out)} iref={format_spice_value(iref)} vdd={format_spice_value(vdd)}

{models}

{circuit_body.strip()}

.dc Vout 0 {{vdd}} {format_spice_value(dc_step)}
.save v(out) i(Vmeas)
.end
"""

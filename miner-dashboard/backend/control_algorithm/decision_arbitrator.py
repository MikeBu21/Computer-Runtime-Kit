# -*- coding: utf-8 -*-
"""
Schiedsrichter (Akteur 3) zwischen Einspeisungs-Vermeidung und Reserve-Planung.

Akteur 1: Einspeisung vermeiden / proaktives Entladen Richtung Morgen-Checkpoint
Akteur 2: Energie-Budget / Schlechtwetter-Reserve (Nacht ohne PV drosseln)
Akteur 3: balanciert beide – Export nur mit nötiger Last, Reserve darf darüber hinaus sparen.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple

# Bindings aus der Energiebilanz, die Export-/Entlade-Priorität signalisieren
EXPORT_PRIORITY_BINDINGS = frozenset(
    {
        "export_avoidance",
        "proactive_discharge",
        "near_term_discharge",
        "max_soc",
        "discharge_above_max",
    }
)

# Bindings: Speicher aufladen / Reserve – Miner-Last drosseln, Export-Guard nicht hochlatchen
RESERVE_PRIORITY_BINDINGS = frozenset(
    {
        "pre_storm_charge",
        "survival_mode",
        "min_soc",
        "min_soc_emergency",
    }
)


def export_priority_active(
    *,
    discharge_mode: bool,
    export_mode: bool,
    binding: str,
    state: Dict[str, Any],
    live_export_kw: float = 0.0,
    learn_thr: float = 0.0,
) -> bool:
    """True wenn Akteur-1-Logik (kein Einspeisen) gerade führend ist."""
    if live_export_kw >= learn_thr and learn_thr > 0:
        return True
    if export_mode or discharge_mode:
        return True
    if str(binding or "") in EXPORT_PRIORITY_BINDINGS:
        return True
    if reserve_priority_active(binding=binding, budget_kw=0.0, morning_threat=False):
        return False
    return bool(state.get("export_guard_active"))


def learned_fill_ceiling_percent(
    config: Dict[str, Any],
    state: Optional[Dict[str, Any]] = None,
    *,
    live: Optional[Dict[str, Any]] = None,
) -> float:
    """Gelernte Füll-Decke (Band), nie über dem harten Max-SoC.

    Das ist das Ziel für das Lade-Soll. Hard-Max (typisch 95 %) bleibt
    nur die Notgrenze.
    """
    try:
        hard = float((config or {}).get("max_soc_percent") or 95.0)
    except (TypeError, ValueError):
        hard = 95.0
    ceiling = hard
    try:
        from control_algorithm.storage_band_learning import effective_planning_max_soc

        ceiling = float(
            effective_planning_max_soc(config or {}, state or {}, live=live)
        )
    except Exception:
        try:
            from control_algorithm.steering_learning import get_steering_params

            raw = get_steering_params(state or {}).get("band_max_target_pct")
            if raw is not None:
                ceiling = float(raw)
        except Exception:
            evening = (config or {}).get("evening_soc_percent")
            if evening is not None:
                try:
                    ceiling = float(evening)
                except (TypeError, ValueError):
                    ceiling = hard
    if ceiling <= 0:
        ceiling = hard
    return round(min(hard, ceiling), 2)


def battery_can_absorb(
    *,
    soc_percent: Optional[float],
    ceiling_percent: float,
    band_percent: float = 5.0,
    charge_at_limit: bool = False,
) -> bool:
    """True solange unter der gelernten Decke noch Platz ist.

    charge_at_limit: das Lade-Soll steht an der kW-Grenze, der Rest
    darf an den Miner. Ohne lesbaren SoC gilt der Speicher als nicht
    aufnahmefähig – der Export-Floor behält den Überschuss.
    """
    if charge_at_limit:
        return False
    if soc_percent is None:
        return False
    try:
        soc = float(soc_percent)
        ceiling = float(ceiling_percent)
        band = max(0.0, float(band_percent or 0.0))
    except (TypeError, ValueError):
        return False
    return soc < ceiling - band


def reserve_priority_active(
    *,
    binding: str,
    budget_kw: float,
    morning_threat: bool,
) -> bool:
    """True wenn Reserve/Sparen Vorrang vor voller Flotte hat."""
    if morning_threat:
        return True
    b = str(binding or "")
    if b in RESERVE_PRIORITY_BINDINGS:
        return True
    if b.startswith("checkpoint_") and budget_kw < 0.05:
        return True
    return False


def plan_surplus_battery_charge(
    *,
    live_export_kw: float,
    pv_surplus_kw: float,
    soc_percent: Optional[float],
    target_soc_percent: float,
    charge_kw: float,
    charge_limit_kw: Optional[float],
    learn_thr: float,
    near_target_band_percent: float = 5.0,
    binding: str = "",
) -> Dict[str, Any]:
    """Lade-Soll für gemessenen PV-Überschuss, bevor der Export-Floor Miner stapelt.

    Der Floor kennt nur ganze Geräte. Was der Speicher noch aufnehmen kann, wird
    hier vom Überschuss abgezogen. Der Floor und das Hochsetzen des Miner-Budgets
    sehen nur den Rest.

    Grenzen, die sonst nirgends als eigene Lade-Regel stehen:
    - „Nahe Ziel“ ist inklusive: SOC >= Ziel minus Band. Das Band ist
      max_soc_under_target_percent (Standard 5 Punkte). Dieselbe Distanz nutzt
      der Planer schon als „hoher Ladestand“ unter dem Max-SOC. Ein engeres
      Band gibt es nicht.
    - Ohne lesbaren SOC wird nicht hochgeregelt. Ob der Speicher den Überschuss
      verträgt, ist dann nicht bekannt, der Floor behält ihn.
    - charge_limit_kw ist die Decke in kW. None heißt: im Planer ist keine
      Wechselrichter-Grenze hinterlegt (die Ampere-Grenze liegt in den
      BMS-Einstellungen, nicht hier). Der Soll darf dann um den vollen
      Überschuss steigen. Eine still erfundene kW-Decke gibt es nicht.
    - Positives charge_kw ist die schon laufende Ladung. Negativ heißt Entladen
      und zählt nicht als Basis, sonst würde der Soll zu klein.
    - Ein Überschuss unter einem Miner-Gerät geht trotzdem in den Speicher.
      Der Soll wird dabei nicht künstlich auf die Geräte-Nennleistung angehoben.
      Über der Nennleistung liegt er nur, wenn der Überschuss selbst größer ist.
    - survival_mode und die anderen Reserve-Bindings sind kein Grund, den
      Überschuss liegen zu lassen. Sie begrenzen weiter die Miner-Last, nicht
      das Einlagern von Leistung, die schon ins Netz läuft.
    - Unter der Lern-Schwelle und unter 0,5 kW PV-Überschuss ist es dasselbe
      Rauschen, das der Export-Floor schon ignoriert.
    """
    export_kw = max(0.0, float(live_export_kw or 0.0))
    pv_extra_kw = max(0.0, float(pv_surplus_kw or 0.0))
    thr = float(learn_thr or 0.0)
    # learn_thr <= 0 ist im Planer nicht als „jedes Watt zählt“ definiert.
    # 0,05 kW ist die bestehende Totzone der Batterie-Regelung (halten unter 0,05).
    if thr <= 0:
        thr = 0.05
    band = max(0.0, float(near_target_band_percent or 0.0))
    baseline = float(charge_kw or 0.0)
    if baseline < 0:
        baseline = 0.0
    target = float(target_soc_percent)

    def _idle(skipped: str, message: str) -> Dict[str, Any]:
        return {
            "charge_setpoint_kw": round(baseline, 3),
            "added_kw": 0.0,
            "residual_export_kw": round(export_kw, 3),
            "residual_pv_surplus_kw": round(pv_extra_kw, 3),
            "covers_export": False,
            "skipped": skipped,
            "binding": str(binding or ""),
            "message": message,
        }

    surplus = export_kw if export_kw >= thr else 0.0
    if pv_extra_kw >= 0.5:
        surplus = max(surplus, pv_extra_kw)
    if surplus <= 0:
        return _idle("no_surplus", "")

    if soc_percent is None:
        return _idle(
            "soc_unknown",
            "Überschuss nicht in den Speicher: Ladestand fehlt, Export-Floor behält ihn.",
        )
    soc = float(soc_percent)
    if soc >= target - band:
        return _idle(
            "near_target",
            (
                f"Überschuss nicht in den Speicher: Ladestand {soc:.0f} % "
                f"nahe Ziel {target:.0f} % (Band {band:.0f} Punkte)."
            ),
        )

    room: Optional[float] = None
    if charge_limit_kw is not None:
        try:
            room = max(0.0, float(charge_limit_kw) - baseline)
        except (TypeError, ValueError):
            room = None
    if room is not None and room <= 0.05:
        limit_txt = float(charge_limit_kw or 0.0)
        return _idle(
            "at_limit",
            (
                f"Überschuss nicht in den Speicher: Ladegrenze {limit_txt:.2f} kW "
                f"erreicht, Export-Floor behält {export_kw:.2f} kW."
            ),
        )

    take = surplus if room is None else min(surplus, room)
    setpoint = baseline + take
    residual_export = max(0.0, export_kw - take)
    residual_pv = max(0.0, pv_extra_kw - take)
    covers = take > 0.05 and residual_export < thr and residual_pv < 0.5
    mode = str(binding or "").strip()
    mode_txt = f", {mode}" if mode else ""
    if room is not None and take + 0.05 < surplus:
        message = (
            f"Überschuss {surplus:.2f} kW, Ladegrenze lässt {take:.2f} kW zu, "
            f"Lade-Soll {setpoint:.2f} kW, Rest {residual_export:.2f} kW "
            f"für den Export-Floor{mode_txt}."
        )
    else:
        message = (
            f"Überschuss {surplus:.2f} kW in den Speicher, Lade-Soll {setpoint:.2f} kW "
            f"(vor Export-Floor{mode_txt})."
        )
    return {
        "charge_setpoint_kw": round(setpoint, 3),
        "added_kw": round(take, 3),
        "residual_export_kw": round(residual_export, 3),
        "residual_pv_surplus_kw": round(residual_pv, 3),
        "covers_export": covers,
        "skipped": None,
        "binding": mode,
        "message": message,
    }


def compute_export_absorb_floor(
    devices: List[Dict[str, Any]],
    *,
    live_export_kw: float,
    learn_thr: float,
    pv_surplus_kw: float = 0.0,
    peak_spill_boost: float = 0.0,
) -> float:
    """
    Mindest-Last nur um Live-Einspeisung / PV-Überschuss zu absorbieren –
    nicht die volle Flotte.
    """
    if live_export_kw < learn_thr and pv_surplus_kw < 0.5:
        return 0.0
    need = max(
        live_export_kw + 0.5 if live_export_kw >= learn_thr else 0.0,
        pv_surplus_kw + 0.5 if pv_surplus_kw >= 0.5 else 0.0,
    )
    if need <= 0:
        return 0.0
    if peak_spill_boost > 0.05:
        need = need * (1.0 + peak_spill_boost * 0.35)
    try:
        from control_algorithm.planner import sort_for_resume

        ordered = sort_for_resume(list(devices))
    except Exception:
        ordered = list(devices)
    stacked = 0.0
    for d in ordered:
        stacked += float(d.get("power_kw") or 0)
        if stacked + 0.05 >= need:
            break
    return round(stacked, 3)


# Defizit-Notbremse: Horizon-Budget weg, Batterie nimmt keinen Überschuss auf,
# SoC noch innerhalb dieses Abstands über dem Morgen-Floor.
DEFICIT_BRAKE_BUDGET_KW = 0.05
DEFICIT_BRAKE_CHARGE_KW = 0.5
DEFICIT_BRAKE_SOC_MARGIN = 8.0


def deficit_brake_active(
    *,
    budget_kw: float,
    battery_power_kw: Optional[float],
    soc: Optional[float],
    morning_soc_percent: Optional[float],
) -> bool:
    """True wenn der Anker-Cap eine Pause nicht mehr blockieren darf.

    Die Bremse ist: das Planner-Surplus ist weg (budget_kw ≤ 0,05 kW), die
    Batterie nimmt keinen Überschuss auf (battery_power_kw ≤ 0,5 kW, also
    nicht klar am Laden) und der SoC liegt innerhalb von 8 Punkten über dem
    Morgen-Floor (soc < morning_soc_percent + 8). PV unter der Hauslast ist
    keine Bedingung — tagsüber kann PV das Haus decken und der Miner trotzdem
    aus einem Speicher laufen, der nicht im Überschuss lädt.

    Fehlende SoC-/Batterie-/Floor-Werte lösen nicht aus, damit bestehende
    Anker-Caps ohne Live-Snapshot bleiben.
    """
    try:
        if float(budget_kw) > DEFICIT_BRAKE_BUDGET_KW:
            return False
    except (TypeError, ValueError):
        return False
    if battery_power_kw is None or soc is None or morning_soc_percent is None:
        return False
    try:
        if float(battery_power_kw) > DEFICIT_BRAKE_CHARGE_KW:
            return False
        if float(soc) >= float(morning_soc_percent) + DEFICIT_BRAKE_SOC_MARGIN:
            return False
    except (TypeError, ValueError):
        return False
    return True


def _deficit_brake_cap(budget_kw: float) -> float:
    """Echtes Planner-Budget. ≤ 0,05 kW zählt als 0, nicht als Ankerleistung."""
    try:
        budget = float(budget_kw)
    except (TypeError, ValueError):
        budget = 0.0
    if budget <= DEFICIT_BRAKE_BUDGET_KW:
        return 0.0
    return round(max(0.0, budget), 3)


def _anchor_kw_from_plan(priority_plan: Dict[str, Any]) -> float:
    total = 0.0
    for row in priority_plan.get("devices") or []:
        if str(row.get("role") or "") == "anchor":
            try:
                total += float(row.get("power_kw") or 0)
            except (TypeError, ValueError):
                pass
    return round(total, 3)


def compute_balanced_load_cap(
    *,
    budget_kw: float,
    preferred_kw: float,
    priority_plan: Dict[str, Any],
    export_absorb_floor: float,
    reserve_priority: bool,
    live_export_kw: float,
    learn_thr: float,
    sustainable_cap: Optional[float] = None,
    binding: str = "",
    storage_can_absorb: bool = False,
    pv_kw: Optional[float] = None,
    house_kw: Optional[float] = None,
    battery_power_kw: Optional[float] = None,
    soc: Optional[float] = None,
    morning_soc_percent: Optional[float] = None,
) -> Tuple[float, float, str]:
    """
    Berechnet nachhaltige Max-Last und Export-Mindest-Floor.

    pv_kw und house_kw kommen aus dem Live-Snapshot. Sie lösen die
    Defizit-Notbremse nicht aus (PV kann über der Hauslast liegen, während
    der Miner aus dem Speicher läuft).

    Returns (effective_cap_kw, export_floor_kw, mode_label)
    """
    anchor_kw = _anchor_kw_from_plan(priority_plan)
    export_floor = 0.0
    if live_export_kw >= learn_thr:
        export_floor = max(0.0, float(export_absorb_floor))

    sus = sustainable_cap
    if sus is not None:
        try:
            sus = max(0.0, float(sus))
        except (TypeError, ValueError):
            sus = None

    brake = deficit_brake_active(
        budget_kw=budget_kw,
        battery_power_kw=battery_power_kw,
        soc=soc,
        morning_soc_percent=morning_soc_percent,
    )

    # Reserve / Vorladung / Morgen-Floor: mathematisch teilweise Last erlauben
    if reserve_priority and live_export_kw < learn_thr:
        b = str(binding or "")
        # Defizit-Notbremse vor Anker-Pin: gilt für Vorladung/Überleben und für
        # den Morgen-Floor-Zweig (sonst bleibt die Pause-Schwelle über dem Anker).
        if brake:
            return _deficit_brake_cap(budget_kw), 0.0, "Defizit-Notbremse"
        # Vorladung/Überleben ohne Einspeisung: nur Anker – auch wenn Füllplan Budget aufbläht.
        # Ein Start trotz Defizit wird nicht hier verhindert, sondern im
        # Lastplaner: bei Horizont-Defizit überspringt Export-Modus das
        # Surplus-Gate nicht, solange der Speicher noch laden kann.
        if b in ("pre_storm_charge", "survival_mode"):
            cap = round(max(0.0, anchor_kw), 3)
            label = (
                "Schlechtwetter-Vorladung"
                if b == "pre_storm_charge"
                else "Überlebensmodus"
            )
            return cap, 0.0, label
        if sus is not None and sus > 0:
            cap = max(anchor_kw, min(sus, preferred_kw if preferred_kw > 0 else sus))
        elif budget_kw > 0.05:
            cap = max(budget_kw, anchor_kw)
        elif preferred_kw > 0.05:
            cap = min(preferred_kw, sus if sus is not None else preferred_kw)
        else:
            cap = anchor_kw
        cap = round(max(0.0, cap), 3)
        label = str(binding or "reserve")
        if label == "pre_storm_charge":
            label = "Schlechtwetter-Vorladung"
        elif label == "survival_mode":
            label = "Überlebensmodus"
        elif label == "morning_floor":
            label = "Morgen-Floor"
        return cap, 0.0, label

    # Live-Einspeisung + optional Reserve-Stress
    if live_export_kw >= learn_thr or export_floor > 0:
        if reserve_priority and sus is not None:
            cap = round(max(export_floor, min(sus, preferred_kw or sus)), 3)
        else:
            cap = round(
                max(
                    budget_kw,
                    export_floor,
                    preferred_kw if budget_kw < 0.05 else 0.0,
                ),
                3,
            )
        return cap, export_floor, "export+reserve" if reserve_priority else "export"

    if budget_kw > 0.05:
        return round(max(budget_kw, preferred_kw), 3), 0.0, "budget"
    if brake:
        return _deficit_brake_cap(budget_kw), 0.0, "Defizit-Notbremse"
    if preferred_kw > 0.05:
        return round(preferred_kw, 3), 0.0, "plan"
    return round(anchor_kw, 3), 0.0, "anchor_only"


def reconcile_export_guard(
    state: Dict[str, Any],
    *,
    binding: str,
    live_export_kw: float,
    learn_thr: float,
    soc: Optional[float],
    checkpoint_soc: float,
    balanced_cap: float,
    export_absorb_floor: float,
    reserve_priority: bool,
) -> List[str]:
    """
    Export-Guard an Schiedsrichter-Entscheidung anpassen:
    - Reserve/Vorladung ohne Einspeisung → Guard löschen
    - Live-Einspeisung → Floor nur auf Absorb-Last (nicht volle Flotte)
    - Sonst Floor an nachhaltiges Cap senken
    """
    messages: List[str] = []

    if reserve_priority and live_export_kw < learn_thr:
        if state.get("export_guard_active"):
            maybe_clear_export_guard(
                state,
                soc=soc,
                checkpoint_soc=checkpoint_soc,
                force=True,
            )
            label = str(binding or "Reserve")
            if label == "pre_storm_charge":
                label = "Schlechtwetter-Vorladung"
            messages.append(
                f"Schiedsrichter: Export-Guard aus – {label} "
                f"(keine Live-Einspeisung, Sparen hat Vorrang)."
            )
        return messages

    if live_export_kw >= learn_thr:
        floor = max(export_absorb_floor, 0.0)
        update_export_guard(
            state,
            active=True,
            floor_kw=floor,
            reason=(
                f"Einspeisung {live_export_kw:.2f} kW absorbieren "
                f"(Floor {floor:.1f} kW, nicht volle Flotte)"
            ),
            soc=soc,
            checkpoint_soc=checkpoint_soc,
            allow_lower=True,
        )
        messages.append(
            f"Schiedsrichter: Export-Floor {floor:.1f} kW "
            f"(nur nötige Last gegen {live_export_kw:.2f} kW Einspeisung)."
        )
        return messages

    prev = float(state.get("export_guard_floor_kw") or 0)
    if state.get("export_guard_active") and balanced_cap + 0.05 < prev:
        lower_export_guard_for_morning(
            state,
            floor_kw=balanced_cap,
            reason=(
                f"Schiedsrichter: Cap {balanced_cap:.1f} kW "
                f"(sticky {prev:.1f} kW → nachhaltig)"
            ),
        )
        messages.append(
            f"Schiedsrichter: Export-Guard {prev:.1f} → {balanced_cap:.1f} kW "
            f"(mathematisch nachhaltige Last)."
        )
    elif not state.get("export_guard_active"):
        update_export_guard(
            state,
            active=False,
            floor_kw=0.0,
            reason="",
            soc=soc,
            checkpoint_soc=checkpoint_soc,
        )
    return messages


def update_export_guard(
    state: Dict[str, Any],
    *,
    active: bool,
    floor_kw: float,
    reason: str,
    soc: Optional[float],
    checkpoint_soc: float,
    allow_lower: bool = False,
) -> None:
    """
    Sticky Latch: einmal aktiv, bleibt bis SOC nahe Morgen-Ziel –
    verhindert Nacht-Oszillation (ein → aus → ein).

    allow_lower=True: Floor darf sinken (Morgen-Floor / Schiedsrichter-Cap).
    """
    if active:
        prev = float(state.get("export_guard_floor_kw") or 0)
        state["export_guard_active"] = True
        new_floor = float(floor_kw)
        if allow_lower:
            state["export_guard_floor_kw"] = round(new_floor, 3)
        else:
            state["export_guard_floor_kw"] = round(max(prev, new_floor), 3)
        state["export_guard_reason"] = reason
        return

    if not state.get("export_guard_active"):
        return
    if soc is not None and float(soc) <= float(checkpoint_soc) + 2.0:
        state["export_guard_active"] = False
        state["export_guard_floor_kw"] = 0.0
        state["export_guard_reason"] = None


def maybe_clear_export_guard(
    state: Dict[str, Any],
    *,
    soc: Optional[float],
    checkpoint_soc: float,
    force: bool = False,
) -> None:
    if force or (
        state.get("export_guard_active")
        and soc is not None
        and float(soc) <= float(checkpoint_soc) + 2.0
    ):
        state["export_guard_active"] = False
        state["export_guard_floor_kw"] = 0.0
        state["export_guard_reason"] = None


def lower_export_guard_for_morning(
    state: Dict[str, Any],
    *,
    floor_kw: float,
    reason: str,
) -> None:
    """Export-Guard-Floor auf nachhaltiges Cap senken (nicht sticky max)."""
    state["export_guard_active"] = True
    state["export_guard_floor_kw"] = round(max(0.0, float(floor_kw)), 3)
    state["export_guard_reason"] = reason


def arbitrate_load_decisions(
    *,
    actor1_actions: List[Dict[str, Any]],
    actor2_actions: List[Dict[str, Any]],
    other_actions: List[Dict[str, Any]],
    export_priority: bool,
    export_floor_kw: float,
    devices_by_ip: Dict[str, Dict[str, Any]],
    allow_actor2_resume: bool = False,
    balanced_cap_kw: Optional[float] = None,
    reserve_priority: bool = False,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    Merged geplante Aktionen.

    Bei Export-Vorrang:
    - Resume von Akteur 1 bleiben
    - Pause von Akteur 2 darf Last unter export_floor_kw drücken, wenn
      balanced_cap_kw gesetzt und Reserve-Priorität – gestaffelt sparen
    - Pause auf IP, die Akteur 1 gerade einschaltet → verworfen
    """
    messages: List[str] = []
    actor1_resume_ips: Set[str] = {
        str(a.get("ip"))
        for a in actor1_actions
        if a.get("action") == "resume" and a.get("ip")
    }

    cap = balanced_cap_kw
    floor = float(export_floor_kw)
    if cap is not None and cap + 0.05 < floor and reserve_priority:
        floor = max(0.0, cap)
        messages.append(
            f"Schiedsrichter: Export-Floor auf {floor:.1f} kW begrenzt "
            f"(Reserve-Cap {cap:.1f} kW)."
        )

    if not export_priority:
        return other_actions + actor1_actions + actor2_actions, messages

    if floor > 0:
        messages.append(
            f"Schiedsrichter: Export-Mindest-Last {floor:.1f} kW "
            f"(Budget-Pausen nur darüber hinaus)."
        )
    elif reserve_priority and cap is not None:
        messages.append(
            f"Schiedsrichter: Reserve-Cap {cap:.1f} kW – "
            f"gestaffelt sparen, hohe Priorität bleibt."
        )
    else:
        messages.append(
            "Schiedsrichter: Einspeisungs-Vermeidung (Akteur 1) vor "
            "Reserve-Budget (Akteur 2)."
        )

    filtered_actor2: List[Dict[str, Any]] = []
    simulated_load = float(floor if floor > 0 else (cap or 0.0))

    for act in actor2_actions:
        action = act.get("action")
        ip = str(act.get("ip") or "")
        if action == "pause" and ip in actor1_resume_ips:
            messages.append(
                f"Schiedsrichter verwirft Budget-Aus für {ip}: "
                f"gerade für Einspeisungs-Vermeidung eingeschaltet."
            )
            continue
        if action == "pause":
            pwr = float((devices_by_ip.get(ip) or {}).get("power_kw") or 0)
            min_after = floor if floor > 0 else 0.0
            if cap is not None and reserve_priority and floor <= 0:
                min_after = max(0.0, cap - pwr)
            if simulated_load - pwr + 0.05 < min_after:
                messages.append(
                    f"Schiedsrichter blockiert Budget-Aus für {ip}: "
                    f"würde unter Mindest-Last {min_after:.1f} kW fallen."
                )
                continue
            simulated_load -= pwr
            act = dict(act)
            act["force"] = False
            reason = str(act.get("reason") or "")
            if "Schiedsrichter" not in reason:
                act["reason"] = reason + " · Schiedsrichter: Cap gehalten"
            filtered_actor2.append(act)
            continue
        if action == "resume":
            if allow_actor2_resume:
                pwr = float((devices_by_ip.get(ip) or {}).get("power_kw") or 0)
                simulated_load += pwr
                filtered_actor2.append(act)
                continue
            messages.append(
                f"Schiedsrichter überspringt Budget-Ein für {ip}: "
                f"Export-Vorrang regelt Einschalten."
            )
            continue
        filtered_actor2.append(act)

    merged = _dedupe_by_ip(other_actions + actor1_actions + filtered_actor2, export_priority)
    return merged, messages


def _dedupe_by_ip(
    actions: List[Dict[str, Any]],
    export_priority: bool,
) -> List[Dict[str, Any]]:
    """Pro IP eine Aktion; bei Konflikt Resume (Export/Cohort) schlägt Pause."""
    by_ip: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for act in actions:
        ip = str(act.get("ip") or "")
        if not ip:
            continue
        prev = by_ip.get(ip)
        if prev is None:
            by_ip[ip] = act
            order.append(ip)
            continue
        prev_a = prev.get("action")
        new_a = act.get("action")
        if prev_a == new_a:
            if new_a == "pause" and act.get("force") and not prev.get("force"):
                by_ip[ip] = act
            elif new_a == "resume" or not act.get("force"):
                by_ip[ip] = act
            continue
        if export_priority and new_a == "resume" and prev_a == "pause":
            by_ip[ip] = act
        elif export_priority and new_a == "pause" and prev_a == "resume":
            continue
        elif new_a == "resume" and prev_a == "pause" and not prev.get("force"):
            by_ip[ip] = act
        elif new_a == "pause" and prev_a == "resume" and act.get("force") and not export_priority:
            by_ip[ip] = act
        else:
            by_ip[ip] = act
    return [by_ip[ip] for ip in order]

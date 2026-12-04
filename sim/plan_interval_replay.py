"""Replay the coordinator quarter-plan with different replan intervals and compare.

Reads the same trace directory as ``sim/planner_replay.py``:

- ``history_raw.json``  — {"start", "now", "series": {entity_id: [[iso_ts, state], ...]}}
  for ``sensor.solis_battery_power_net``, ``sensor.nexus_controller_elektriciteitsprijs``,
  ``sensor.nexus_controller_batterijlaadniveau_soc`` and (optionally)
  ``number.kelder_nexus_controller_waarde_opgeslagen_energie`` (REST ``/api/history/period``;
  the history API returns at most ~24 h per query, so fetch consecutive 24 h windows and
  merge them).
- ``forecast_now.json`` — {"forecast": <zonneplan quarter-hour tariff forecast attr>}.
- ``states.json``       — {"settings": {entity_id: state}, "plan_meta": {...}, plus the
  24 h solar/demand forecast entities}. Solar/demand inputs are approximated by tiling
  the current 24 h snapshots over the whole replay window.

Unlike ``planner_replay.py`` (which calls ``plan_quarters`` directly), this tool calls the
real ``NexusCoordinator._async_experimental_quarter_plan`` per tick, so the running-quarter
commitment (``_quarter_commitment``) and the freeze window (``plan_freeze_quarters``) are
replayed faithfully. Each variant (replan interval) runs in its own process, in parallel.

Variants: ``--intervals 300 600 900`` with per-interval tick offsets
(``--offsets 0 0 780``; offset 780 on a 900 s interval ticks at :13/:28/:43/:58, i.e.
2 minutes before the end of each quarter). Ticks are aligned to wall-clock quarter
boundaries; the live coordinator schedules from the control loop (~every interval from
startup), so exact tick phases differ, but the comparison between intervals is what matters.

Per quarter of the window it records the plan in effect at quarter start (last tick before
the quarter) and the initial plan (first tick), then reports where the variants disagree and
how each variant's planned power compares with the actual integrated battery power.

Usage: python sim/plan_interval_replay.py --trace <dir> --hours 48 \
           --intervals 300 600 900 --offsets 0 0 780
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from custom_components.nexus_controller.const import (
    CONF_BATTERY_SOC,
    SET_CAPACITY_CORRECTION,
    SET_EXPORT_INCLUDES_TAX,
    SET_MIN_CONTROL_POWER,
    SET_MIN_DISCHARGE_SOC,
    SET_MIN_EARNINGS,
    SET_NOM_CHARGE_MIN_SURPLUS_W,
    SET_NOM_DISCHARGE_MIN_DEMAND_W,
    SET_PLAN_FREEZE_QUARTERS,
    SET_TAX,
)
from custom_components.nexus_controller.coordinator import NexusCoordinator
from custom_components.nexus_controller.utils import (
    parse_forecast_tax,
    parse_numeric_state,
    parse_price_forecast,
)

QUARTER = timedelta(minutes=15)
DAY = timedelta(hours=24)

BATTERY_POWER = "sensor.solis_battery_power_net"
PRICE = "sensor.nexus_controller_elektriciteitsprijs"
SOC = "sensor.nexus_controller_batterijlaadniveau_soc"
STORED = "number.kelder_nexus_controller_waarde_opgeslagen_energie"
SOLAR_24H = "sensor.kelder_nexus_controller_zonne_opbrengstverwachting_komende_24_uur"
DEMAND_24H = "sensor.kelder_nexus_controller_verbruiksverwachting_komende_24_uur"


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts).astimezone(UTC)


def _series(trace: dict, entity: str) -> list[tuple[datetime, float | None]]:
    raw = trace["series"].get(entity, [])
    return [(_parse(ts), parse_numeric_state(state)) for ts, state in raw]


def _value_at(series: list[tuple[datetime, float | None]], t: datetime) -> float | None:
    value = None
    for ts, v in series:
        if ts > t:
            break
        if v is not None:
            value = v
    return value


def _quarter_start(t: datetime) -> datetime:
    return t.replace(minute=t.minute - t.minute % 15, second=0, microsecond=0)


def _integrate_power(
    series: list[tuple[datetime, float | None]], start: datetime, end: datetime
) -> float:
    """Average battery power (W, + = discharge) over [start, end), trapezoidal."""
    pts = [(ts, v) for ts, v in series if start <= ts < end and v is not None]
    if len(pts) < 2:
        v = _value_at(series, start)
        return v if v is not None else 0.0
    pts = [(start, _value_at(series, start))] + pts + [(end, pts[-1][1])]
    area = 0.0
    for (t0, v0), (t1, v1) in zip(pts, pts[1:], strict=False):
        if v0 is None or v1 is None:
            continue
        area += (v0 + v1) / 2 * (t1 - t0).total_seconds()
    return area / max(1.0, (end - start).total_seconds())


def _load_trace(trace_dir: Path) -> dict:
    history = json.loads((trace_dir / "history_raw.json").read_text())
    forecast_raw = json.loads((trace_dir / "forecast_now.json").read_text())["forecast"]
    states = json.loads((trace_dir / "states.json").read_text())

    def setting(prefix: str, key_suffix: str, default: float) -> float:
        for eid, state in states.get("settings", {}).items():
            if eid.startswith(prefix) and eid.endswith(key_suffix):
                try:
                    return float(state)
                except (TypeError, ValueError):
                    return default
        return default

    settings = {
        SET_MIN_DISCHARGE_SOC: setting("number.", "minimale_soc_om_te_ontladen", 10),
        SET_MIN_EARNINGS: setting("number.", "minimaal_gewenste_winst_per_kwh", 0.10),
        SET_EXPORT_INCLUDES_TAX: any(
            eid.endswith("teruglevering_vergoed_incl_belasting") and state == "on"
            for eid, state in states.get("settings", {}).items()
        ),
        SET_TAX: setting("number.", "belasting_per_kwh_terugval", 0.11),
        SET_PLAN_FREEZE_QUARTERS: setting(
            "number.", "bevries_geplande_niet_nom_kwartieren_kwartieren_0_alleen_lopende", 12
        ),
        SET_MIN_CONTROL_POWER: setting(
            "number.", "minimaal_te_regelen_vermogen_beide_richtingen", 200
        ),
        SET_NOM_CHARGE_MIN_SURPLUS_W: setting(
            "number.", "minimaal_voorspeld_zonne_overschot_voor_nom_laden_w", 0
        ),
        SET_NOM_DISCHARGE_MIN_DEMAND_W: setting(
            "number.", "minimaal_voorspeld_huisverbruik_voor_nom_ontladen_w", 0
        ),
        SET_CAPACITY_CORRECTION: any(
            eid.endswith("automatische_batterijcapaciteitscorrectie") and state == "on"
            for eid, state in states.get("settings", {}).items()
        ),
    }
    capacity = float(states.get("plan_meta", {}).get("effective_capacity_kwh", 20.48))
    stored_default = setting("number.", "waarde_opgeslagen_energie", 0.10)
    return {
        "history": history,
        "forecast_raw": forecast_raw,
        "settings": settings,
        "capacity": capacity,
        "stored_default": stored_default,
        "solar_slots": states.get(SOLAR_24H, {}).get("slots") or [],
        "demand_slots": states.get(DEMAND_24H, {}).get("slots") or [],
    }


def _tiled_maps(trace: dict, first_q: datetime, last_q: datetime) -> tuple[dict, list[dict]]:
    """Solar kWh per quarter and demand slots, tiled by 24 h over [first_q, last_q]."""
    solar_by_q: dict[datetime, float] = {}
    house_by_q: dict[datetime, float | None] = {}
    for slot in trace["solar_slots"]:
        try:
            solar_by_q[_parse(slot["start"])] = float(slot.get("pv_w") or 0.0) * 0.25 / 1000
        except (KeyError, TypeError, ValueError):
            continue
    for slot in trace["demand_slots"]:
        try:
            house_by_q[_parse(slot["start"])] = slot.get("total_w")
        except (KeyError, TypeError, ValueError):
            continue
    if not solar_by_q or not house_by_q:
        return {}, []
    base_solar = min(solar_by_q)
    base_house = min(house_by_q)
    tiled_solar = {}
    tiled_house = {}
    q = first_q - DAY
    while q <= last_q + DAY:
        tiled_solar[q] = solar_by_q[base_solar + (q - base_solar) % DAY]
        tiled_house[q] = house_by_q[base_house + (q - base_house) % DAY]
        q += QUARTER
    demand_slots = [
        {"start": q.isoformat(), "total_w": w} for q, w in sorted(tiled_house.items())
    ]
    return tiled_solar, demand_slots


def _run_variant(job: tuple) -> dict:
    """Replay one replan-interval variant; returns per-quarter plan records."""
    trace_dir, hours, label, interval_s, offset_s = job
    trace = _load_trace(Path(trace_dir))
    history = trace["history"]
    now = _parse(history["now"])
    window_start = now - timedelta(hours=hours)

    price_series = _series(history, PRICE)
    soc_series = _series(history, SOC)
    stored_series = _series(history, STORED)

    forecast_pts = sorted(parse_price_forecast(trace["forecast_raw"]))
    forecast_taxes = parse_forecast_tax(trace["forecast_raw"])
    fc_by_start = dict(forecast_pts)
    first_q = _quarter_start(window_start)
    last_q = _quarter_start(forecast_pts[-1][0]) if forecast_pts else _quarter_start(now)
    full_forecast: list[tuple[datetime, float]] = []
    q = first_q
    while q <= last_q:
        if q <= now:
            actual = _value_at(price_series, q + timedelta(minutes=1))
            price = actual if actual is not None else fc_by_start.get(q)
        else:
            price = fc_by_start.get(q)
        if price is not None:
            full_forecast.append((q, price))
        q += QUARTER

    solar_by_q, demand_slots = _tiled_maps(trace, first_q, last_q)
    settings = trace["settings"]
    fallback_tax = float(settings[SET_TAX])

    async def executor(fn):
        return fn()

    coord = SimpleNamespace(
        battery_capacity_kwh=trace["capacity"],
        effective_capacity_kwh=trace["capacity"],
        _update_capacity_factor=lambda *a, **k: None,
        price_forecast=list(full_forecast),
        price_forecast_taxes=dict(forecast_taxes),
        settings=dict(settings),
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=trace["stored_default"])),
        demand_details={"slots": demand_slots},
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": dict(solar_by_q),
        _planner_solar_source=lambda: "ml",
        experimental_quarter_plan={},
        _quarter_commitment=None,
        _slot_soc_track=None,
        _capacity_factor=1.0,
    )

    base = _quarter_start(window_start)
    ticks = []
    t = base + timedelta(seconds=offset_s)
    while t <= now:
        ticks.append(t)
        t += timedelta(seconds=interval_s)

    # plan_at_tick[tick] = {quarter_start: (power_w, strategy, profit)}
    plans: list[tuple[datetime, dict[datetime, tuple[float, str, float]]]] = []
    for tick in ticks:
        coord.price_forecast = [(s, p) for s, p in full_forecast if s >= _quarter_start(tick)]
        soc = _value_at(soc_series, tick)
        if soc is None:
            continue
        stored = _value_at(stored_series, tick)
        coord.tracker.state.stored_value = (
            stored if stored is not None else trace["stored_default"]
        )
        data = {CONF_BATTERY_SOC: float(soc), "tax_used": fallback_tax}
        asyncio.run(
            NexusCoordinator._async_experimental_quarter_plan(
                coord, data, tick, (10000, 10000)
            )
        )
        plan = coord.experimental_quarter_plan
        if not isinstance(plan, dict) or not plan.get("slots"):
            continue
        by_q = {}
        for slot in plan["slots"]:
            try:
                qs = _parse(slot["forecast_start"])
            except (KeyError, TypeError, ValueError):
                continue
            by_q[qs] = (
                float(slot.get("power_w") or 0.0),
                str(plan.get("planner_strategy") or "?"),
                float(plan.get("estimated_profit_eur") or 0.0),
            )
        plans.append((tick, by_q))

    # Per quarter in the window: plan in effect at quarter start (last tick <= quarter
    # start) and the initial plan (first tick that covered the quarter).
    quarters = []
    q = first_q
    while q < now:
        quarters.append(q)
        q += QUARTER
    at_start: dict[datetime, tuple[float, str, float] | None] = {}
    initial: dict[datetime, tuple[float, str, float] | None] = {}
    for qs in quarters:
        at_start[qs] = None
        initial[qs] = None
    for tick, by_q in plans:
        for qs in quarters:
            entry = by_q.get(qs)
            if entry is None:
                continue
            if initial[qs] is None:
                initial[qs] = entry
            if tick <= qs + timedelta(seconds=1):
                at_start[qs] = entry
    return {
        "label": label,
        "interval_s": interval_s,
        "offset_s": offset_s,
        "ticks": len(plans),
        "final_profit": plans[-1][1] and next(iter(plans[-1][1].values()))[2] if plans else None,
        "at_start": {q.isoformat(): at_start[q] for q in quarters},
        "initial": {q.isoformat(): initial[q] for q in quarters},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace", required=True, help="directory with the exported JSON files")
    parser.add_argument("--hours", type=float, default=48.0)
    parser.add_argument("--intervals", type=int, nargs="+", default=[300, 600, 900],
                        help="replan intervals in seconds")
    parser.add_argument("--offsets", type=int, nargs="+", default=None,
                        help="tick offset within each interval in seconds "
                             "(default: all 0; use e.g. 0 0 780 for 15 min at :13)")
    parser.add_argument("--out", default=None,
                        help="report JSON path (default: <trace>/interval_report.json)")
    args = parser.parse_args()

    offsets = args.offsets or [0] * len(args.intervals)
    if len(offsets) != len(args.intervals):
        parser.error("--offsets must have one value per interval")
    trace_dir = Path(args.trace)
    jobs = [
        (str(trace_dir), args.hours, f"{interval // 60}min+{offset}s", interval, offset)
        for interval, offset in zip(args.intervals, offsets, strict=True)
    ]

    with ProcessPoolExecutor(max_workers=len(jobs)) as pool:
        results = list(pool.map(_run_variant, jobs))

    history = json.loads((trace_dir / "history_raw.json").read_text())
    now = _parse(history["now"])
    window_start = now - timedelta(hours=args.hours)
    power_series = _series(history, BATTERY_POWER)
    price_series = _series(history, PRICE)
    soc_series = _series(history, SOC)

    first_q = _quarter_start(window_start)
    quarters = []
    q = first_q
    while q < now:
        quarters.append(q)
        q += QUARTER

    labels = [r["label"] for r in results]
    rows = []
    for qs in quarters:
        key = qs.isoformat()
        at = [r["at_start"].get(key) for r in results]
        row = {
            "quarter": key,
            "price": _value_at(price_series, qs + timedelta(minutes=1)),
            "soc": _value_at(soc_series, qs),
            "actual_w": _integrate_power(power_series, qs, qs + QUARTER),
        }
        for label, entry in zip(labels, at, strict=True):
            row[f"plan_{label}"] = entry[0] if entry else None
            row[f"strategy_{label}"] = entry[1] if entry else None
        rows.append(row)

    # Comparison summary.
    diffs = [r for r in rows if len({r[f"plan_{lab}"] for lab in labels}) > 1]
    max_diff = 0.0
    for r in diffs:
        vals = [r[f"plan_{lab}"] for lab in labels if r[f"plan_{lab}"] is not None]
        if len(vals) > 1:
            max_diff = max(max_diff, max(vals) - min(vals))
    per_variant = {}
    for label, r in zip(labels, results, strict=True):
        devs = []
        for row in rows:
            planned = row[f"plan_{label}"]
            if planned is not None and abs(planned) > 1 and abs(row["actual_w"]) > 1:
                devs.append(abs(planned - row["actual_w"]))
        per_variant[label] = {
            "ticks": r["ticks"],
            "final_estimated_profit_eur": r["final_profit"],
            "mean_abs_planned_minus_actual_w": (
                sum(devs) / len(devs) if devs else None
            ),
            "active_quarters_compared": len(devs),
        }
    report = {
        "window": {"start": window_start.isoformat(), "now": now.isoformat()},
        "variants": per_variant,
        "quarters_total": len(rows),
        "quarters_with_different_plan_at_start": len(diffs),
        "max_abs_power_diff_w": max_diff,
        "rows": rows,
    }
    out = Path(args.out) if args.out else trace_dir / "interval_report.json"
    out.write_text(json.dumps(report, indent=1))

    print(f"window {window_start:%Y-%m-%d %H:%M}Z .. {now:%Y-%m-%d %H:%M}Z, "
          f"{len(rows)} quarters")
    for label, stats in per_variant.items():
        print(f"  {label}: ticks={stats['ticks']} "
              f"final_profit={stats['final_estimated_profit_eur']} EUR "
              f"mean|planned-actual|={stats['mean_abs_planned_minus_actual_w']} W "
              f"over {stats['active_quarters_compared']} active quarters")
    print(f"quarters where the plan at quarter start differs between variants: "
          f"{len(diffs)}/{len(rows)} (max |dP| = {max_diff:.0f} W)")
    for r in diffs[:40]:
        plans = " | ".join(
            f"{lab}={r[f'plan_{lab}']:.0f}" if r[f"plan_{lab}"] is not None else f"{lab}=None"
            for lab in labels
        )
        print(f"  {r['quarter'][5:16]} price={r['price']} soc={r['soc']} "
              f"actual={r['actual_w']:.0f}  {plans}")
    print(f"report: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

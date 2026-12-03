"""Replay the quarter planner over an exported history window and compare with actuals.

Fetches are done separately (see docs); this tool reads a trace directory with:

- ``history_raw.json``  — {"start", "now", "series": {entity_id: [[iso_ts, state], ...]}}
  for ``sensor.solis_battery_power_net``, ``sensor.nexus_controller_elektriciteitsprijs``
  and ``sensor.nexus_controller_batterijlaadniveau_soc`` (REST ``/api/history/period``).
- ``forecast_now.json`` — {"forecast": <zonneplan quarter-hour tariff forecast attr>}.
- ``states.json``       — current settings, plan metadata and the 24 h solar/demand
  forecast slots (solar/demand inputs are approximated by these current snapshots).

It re-runs ``plan_quarters`` every 5 minutes exactly like the coordinator does, then
compares, per quarter: the initial plan (first tick), the plan in effect when the
quarter started (last replan), the actual battery power, and the same under a
"freeze the next H hours" policy (H = --freeze, solar/NOM-charge slots excepted).

Usage: python sim/planner_replay.py --trace <dir> [--hours 20] [--freeze 0 2 3]
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from custom_components.nexus_controller.quarter_planner import (
    forecast_quarters_with_current,
    plan_quarters,
)
from custom_components.nexus_controller.utils import (
    parse_forecast_tax,
    parse_numeric_state,
    parse_price_forecast,
)

QUARTER = timedelta(minutes=15)
REPLAY_INTERVAL_S = 900

BATTERY_POWER = "sensor.solis_battery_power_net"
PRICE = "sensor.nexus_controller_elektriciteitsprijs"
SOC = "sensor.nexus_controller_batterijlaadniveau_soc"
SOLAR_24H = "sensor.kelder_nexus_controller_zonne_opbrengstverwachting_komende_24_uur"
DEMAND_24H = "sensor.kelder_nexus_controller_verbruiksverwachting_komende_24_uur"


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts).astimezone(UTC)


def _series(trace: dict, entity: str) -> list[tuple[datetime, float | None]]:
    out = []
    for ts, state in trace["series"].get(entity, []):
        out.append((_parse(ts), parse_numeric_state(state)))
    return out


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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace", required=True, help="directory with the exported JSON files")
    parser.add_argument("--hours", type=float, default=20.0)
    parser.add_argument("--interval", type=int, default=900, help="replan interval in seconds")
    parser.add_argument("--freeze", type=float, nargs="*", default=[0.0, 2.0, 3.0],
                        help="commit horizons in hours to compare (0 = current behavior)")
    parser.add_argument("--freeze-exempt", choices=["solar", "nom"], default="solar",
                        help="which committed slots stay replannable: only solar/NOM-charge "
                             "('solar', previous behavior) or all NOM blocks incl. NOM "
                             "discharge ('nom')")
    args = parser.parse_args()

    trace_dir = Path(args.trace)
    history = json.loads((trace_dir / "history_raw.json").read_text())
    forecast_raw = json.loads((trace_dir / "forecast_now.json").read_text())["forecast"]
    states = json.loads((trace_dir / "states.json").read_text())

    now = _parse(history["now"])
    window_start = now - timedelta(hours=args.hours)

    power_series = _series(history, BATTERY_POWER)
    price_series = _series(history, PRICE)
    soc_series = _series(history, SOC)

    settings = states.get("settings", {})
    plan_meta = states.get("plan_meta", {})

    def setting(prefix: str, key_suffix: str, default: float) -> float:
        for eid, state in settings.items():
            if eid.startswith(prefix) and eid.endswith(key_suffix):
                try:
                    return float(state)
                except (TypeError, ValueError):
                    return default
        return default

    export_includes_tax = any(
        eid.endswith("teruglevering_vergoed_incl_belasting") and state == "on"
        for eid, state in settings.items()
    )
    min_soc = setting("number.", "minimale_soc_om_te_ontladen", 10)
    min_earnings = setting("number.", "minimaal_gewenste_winst_per_kwh", 0.10)
    fallback_tax = setting("number.", "belasting_per_kwh_terugval", 0.11)
    min_control = setting("number.", "minimaal_te_regelen_vermogen_beide_richtingen", 200)
    stored_value = setting("number.", "waarde_opgeslagen_energie", 0.10)
    capacity = float(plan_meta.get("effective_capacity_kwh", 20.48))
    export_reserve = min_soc if export_includes_tax else max(30.0, min_soc)

    # Full quarter price curve: actuals for the elapsed window, forecast beyond now.
    forecast_pts = sorted(parse_price_forecast(forecast_raw))
    forecast_taxes = parse_forecast_tax(forecast_raw)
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

    # Solar (kWh) and house demand (W) per quarter from the current 24 h snapshots.
    solar_slots = states.get(SOLAR_24H, {}).get("slots") or []
    demand_slots = states.get(DEMAND_24H, {}).get("slots") or []
    solar_by_q = {}
    for slot in solar_slots:
        try:
            solar_by_q[_parse(slot["start"])] = float(slot.get("pv_w") or 0.0) * 0.25 / 1000
        except (KeyError, TypeError, ValueError):
            continue
    house_by_q = {}
    for slot in demand_slots:
        try:
            house_by_q[_parse(slot["start"])] = slot.get("total_w")
        except (KeyError, TypeError, ValueError):
            continue

    def run_plan(t: datetime) -> dict[datetime, tuple[float, str, float]] | None:
        fq = forecast_quarters_with_current(full_forecast, t)
        if not fq:
            return None
        soc = _value_at(soc_series, t)
        if soc is None:
            return None
        prices = [p for _, p, _ in fq]
        durations = [d for _, _, d in fq]
        taxes = (
            [0.0] * len(fq)
            if export_includes_tax
            else [forecast_taxes.get(start, fallback_tax) for start, _, _ in fq]
        )
        solar = [solar_by_q.get(start) for start, _, _ in fq]
        solar_input = solar if all(v is not None for v in solar) else None
        house = [house_by_q.get(start) for start, _, _ in fq]
        try:
            result = plan_quarters(
                prices,
                capacity_kwh=capacity,
                initial_soc_pct=soc,
                min_soc_pct=min_soc,
                max_power_w=10_000,
                efficiency=0.97,
                min_profit_eur_per_kwh=min_earnings,
                export_tax_eur_per_kwh=0.0 if export_includes_tax else fallback_tax,
                initial_value_eur_per_kwh=stored_value,
                export_taxes_eur_per_kwh=taxes,
                solar_kwh=solar_input,
                durations_hours=durations,
                export_reserve_soc_pct=export_reserve,
                house_forecast_w=house,
                nom_charge_min_surplus_w=max(min_control, 0.0),
                nom_discharge_min_demand_w=max(min_control, 0.0),
            )
        except ValueError:
            return None

        def nom_discharge(i: int) -> bool:
            # Same annotation as the coordinator: a discharge slot is NOM when the
            # predicted demand (minus solar) covers the planned power.
            h = house[i] if house is not None else None
            if h is None:
                return False
            s_kwh = solar[i] if solar is not None else None
            s_w = s_kwh * 1000 / durations[i] if s_kwh is not None else 0.0
            demand_slot = max(0.0, h - s_w)
            return (
                0 < result.power_w[i] <= demand_slot
                and demand_slot > max(min_control, 0.0)
            )

        return {
            fq[i][0]: (
                result.power_w[i],
                result.charge_source[i],
                result.soc_pct[i],
                nom_discharge(i),
            )
            for i in range(len(fq))
        }

    # Replay replans every 5 minutes.
    ticks: list[datetime] = []
    t = _quarter_start(window_start)
    while t <= now:
        ticks.append(t)
        t += timedelta(seconds=args.interval)
    tick_plans: list[tuple[datetime, dict]] = []
    initial_plan: dict | None = None
    for t in ticks:
        plan = run_plan(t)
        if plan is None:
            continue
        tick_plans.append((t, plan))
        if initial_plan is None:
            initial_plan = plan

    # Freeze emulation: at each tick, quarters within the horizon keep the value first
    # committed for them, except exempted slots which may be re-frozen. "solar" exempts
    # only NOM-charge slots; "nom" exempts all NOM blocks (NOM charge + NOM discharge),
    # because their solar/demand predictions vary between replans.
    def exempt(slot: tuple) -> bool:
        if slot[1] == "solar":
            return True
        return args.freeze_exempt == "nom" and slot[3]

    freeze_plans: dict[float, list[tuple[datetime, dict]]] = {}
    for horizon_h in args.freeze:
        committed: dict[datetime, tuple] = {}
        per_tick: list[tuple[datetime, dict]] = []
        for t, plan in tick_plans:
            effective: dict[datetime, tuple] = {}
            for q, slot in plan.items():
                if q < t + timedelta(hours=horizon_h) and horizon_h > 0:
                    if q in committed and not exempt(committed[q]):
                        effective[q] = committed[q]
                        continue
                    committed[q] = slot
                effective[q] = slot
            per_tick.append((t, effective))
        freeze_plans[horizon_h] = per_tick

    def plan_at(per_tick, q: datetime):
        chosen = None
        for t, plan in per_tick:
            if t > q:
                break
            if q in plan:
                chosen = plan[q]
        return chosen

    # Actuals per quarter.
    quarters = []
    q = _quarter_start(window_start)
    while q < now:
        quarters.append(q)
        q += QUARTER

    rows = []
    for q in quarters:
        actual_w = _integrate_power(power_series, q, q + QUARTER)
        soc_q = _value_at(soc_series, q + QUARTER - timedelta(seconds=1))
        price = _value_at(price_series, q + timedelta(minutes=1))
        row = {
            "quarter": q.isoformat(),
            "price": price,
            "actual_w": round(actual_w, 1),
            "soc_end": soc_q,
            "initial_w": (
                initial_plan[q][0] if initial_plan and q in initial_plan else None
            ),
            "final_w": (plan_at(tick_plans, q) or (0.0,))[0],
        }
        for horizon_h, per_tick in freeze_plans.items():
            slot = plan_at(per_tick, q)
            row[f"freeze{horizon_h:g}h_w"] = slot[0] if slot else None
        rows.append(row)

    def deviation(get_w) -> float:
        devs = [
            abs((get_w(r) or 0.0) - r["actual_w"])
            for r in rows
            if abs(r["actual_w"]) > 100 or abs(get_w(r) or 0.0) > 100
        ]
        return sum(devs) / len(devs) if devs else 0.0

    def _block_entry(block: list) -> tuple:
        energy = sum(v for _, v in block) * 0.25 / 1000
        return block[0][0][5:16], round(energy, 2)

    def blocks(get_w):
        """All charge/discharge blocks as (first_quarter, kWh) for planned and actual."""
        out = {}
        for label, series_get in (("planned", get_w), ("actual", lambda r: r["actual_w"])):
            seq = [(r["quarter"], series_get(r) or 0.0) for r in rows]
            found = []
            block: list = []
            sign = 0
            for q, v in seq:
                s = -1 if v < -100 else 1 if v > 100 else 0
                if s != 0 and s == sign:
                    block.append((q, v))
                else:
                    if block:
                        found.append(_block_entry(block))
                    sign = s
                    block = [(q, v)] if s != 0 else []
            if block:
                found.append(_block_entry(block))
            out[label] = found
        return out

    print(
        f"window {window_start.isoformat()} .. {now.isoformat()}  capacity={capacity} "
        f"min_soc={min_soc} min_earnings={min_earnings} export_includes_tax={export_includes_tax}"
    )
    print(f"ticks with a plan: {len(tick_plans)} / {len(ticks)}")
    header = f"{'quarter':<21}{'price':>7}{'actualW':>9}{'initW':>9}{'finalW':>9}"
    for horizon_h in args.freeze:
        header += f"{('frz' + str(horizon_h) + 'hW'):>9}"
    header += f"{'socEnd':>7}"
    print(header)
    freeze_keys = [f"freeze{h:g}h_w" for h in args.freeze]
    for r in rows:
        active = abs(r["actual_w"]) >= 100 or any(
            abs(r.get(k) or 0) >= 100 for k in ("initial_w", "final_w", *freeze_keys)
        )
        if not active:
            continue
        line = f"{r['quarter'][5:16]:<21}{(r['price'] or 0):>7.3f}{r['actual_w']:>9.0f}"
        line += f"{(r['initial_w'] or 0):>9.0f}{(r['final_w'] or 0):>9.0f}"
        for horizon_h in args.freeze:
            line += f"{(r[f'freeze{horizon_h:g}h_w'] or 0):>9.0f}"
        line += f"{(r['soc_end'] if r['soc_end'] is not None else float('nan')):>7.1f}"
        print(line)

    print("\nmean |planned - actual| W over active quarters:")
    print(f"  initial plan : {deviation(lambda r: r['initial_w']):8.1f}")
    print(f"  final plan   : {deviation(lambda r: r['final_w']):8.1f}")
    for horizon_h in args.freeze:
        if horizon_h > 0:
            dev = deviation(lambda r, h=horizon_h: r[f"freeze{h:g}h_w"])
            print(f"  freeze {horizon_h:g}h  : {dev:8.1f}")
    variants = [("initial", lambda r: r["initial_w"]), ("final", lambda r: r["final_w"])]
    variants += [
        (f"freeze {h:g}h", (lambda r, h=h: r[f"freeze{h:g}h_w"]))
        for h in args.freeze
        if h > 0
    ]
    bl_actual = blocks(lambda r: r["actual_w"])["actual"]
    print(f"  actual blocks: {bl_actual}")
    for label, get_w in variants:
        bl = blocks(get_w)["planned"]
        print(f"  {label} blocks: {bl}")

    # Plan churn: distinct planned powers for each quarter across ticks that covered it.
    churn = {}
    for q in quarters:
        values = set()
        for t, plan in tick_plans:
            if t > q:
                break
            if q in plan:
                values.add(round(plan[q][0]))
        if len(values) > 1:
            churn[q.isoformat()] = sorted(values)
    print(f"\nquarters whose planned power changed between replans: {len(churn)} / {len(quarters)}")
    for k, v in list(churn.items())[:12]:
        print(f"  {k}: {v}")

    out_path = trace_dir / "planner_replay_report.json"
    out_path.write_text(json.dumps({"rows": rows, "churn": churn}, indent=1, default=str))
    print(f"\nreport written to {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Offline quarter-hour arbitrage prototype; never controls the battery."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache

from .charging import inverter_efficiency
from .const import MAX_BATTERY_POWER_W
from .dispatch import DispatchPlan

MAX_PLANNER_WORK = 20_000_000
MAX_PEAK_SEEDS = 3


def slot_action(power_w: float, charge_source: str, discharge_mode: str) -> str:
    """Map a plan slot to one of the five planner actions."""
    if power_w > 0:
        return "nom_discharge" if discharge_mode == "nom" else "discharge"
    if power_w < 0:
        return "nom_charge" if charge_source == "solar" else "charge"
    return "idle"


@dataclass(frozen=True)
class QuarterPlan:
    """AC power is positive for discharge and negative for charging."""

    power_w: tuple[float, ...]
    soc_pct: tuple[float, ...]
    profit_eur: float
    charge_source: tuple[str, ...] = ()
    strategy: str = "dp"
    # Sale-price floor (EUR/kWh net of export tax) above which export discharge is
    # allowed even below the export reserve: stored value + min profit. None means
    # the caller gave no stored value and below-reserve export stays forbidden.
    export_floor_eur_per_kwh: float | None = None
    # Per-slot discharge mode ("nom"/"export"/"none") chosen by the planner;
    # empty for strategies that do not provide it (the caller falls back to a
    # power-vs-demand heuristic).
    discharge_modes: tuple[str, ...] = ()


def measurement_ages_fresh(
    measurement_ages_s: tuple[float, ...] | None,
    max_measurement_age_s: float | None,
) -> bool:
    """Require a fresh phase-group heartbeat plus fresh SOC and battery-power reports."""
    if (
        measurement_ages_s is None
        or len(measurement_ages_s) != 5
        or max_measurement_age_s is None
        or not math.isfinite(max_measurement_age_s)
        or max_measurement_age_s <= 0
        or any(not math.isfinite(age) or age < 0 for age in measurement_ages_s)
    ):
        return False
    return any(age <= max_measurement_age_s for age in measurement_ages_s[:3]) and all(
        age <= max_measurement_age_s for age in measurement_ages_s[3:]
    )


def current_plan_dispatch(
    slot: dict | None,
    *,
    now: datetime,
    soc_pct: float | None,
    min_soc_pct: float,
    export_reserve_soc_pct: float,
    max_charge_w: float | None,
    max_discharge_w: float | None,
    grid_import_w: float | None,
    battery_power_w: float | None,
    pv_power_w: float | None = None,
    measurement_ages_s: tuple[float, ...] | None = None,
    max_measurement_age_s: float | None = None,
) -> DispatchPlan:
    """Validate one plan slot against current measurements without issuing writes."""
    idle = DispatchPlan("idle", 0.0, "planned_inputs_unavailable")
    if (
        not isinstance(slot, dict)
        or now.tzinfo is None
        or not measurement_ages_fresh(measurement_ages_s, max_measurement_age_s)
    ):
        return idle
    try:
        start = datetime.fromisoformat(slot["start"].replace("Z", "+00:00"))
        duration = float(slot["duration_hours"])
        power = float(slot["power_w"])
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return idle
    values = (
        duration,
        power,
        soc_pct,
        min_soc_pct,
        export_reserve_soc_pct,
        max_charge_w,
        max_discharge_w,
        grid_import_w,
        battery_power_w,
    )
    if any(value is None or not math.isfinite(value) for value in values):
        return idle
    assert soc_pct is not None
    assert max_charge_w is not None
    assert max_discharge_w is not None
    assert grid_import_w is not None
    assert battery_power_w is not None
    if (
        start.tzinfo is None
        or not 0 < duration <= 0.25
        or not 0 <= min_soc_pct <= export_reserve_soc_pct <= 100
        or not 0 <= soc_pct <= 100
        or max_charge_w < 0
        or max_discharge_w < 0
        or not start.timestamp()
        <= now.timestamp()
        < (start + timedelta(hours=duration)).timestamp()
    ):
        return idle
    if power > 0 and max_discharge_w > 0:
        discharge_mode = slot.get("discharge_mode")
        if discharge_mode == "nom" and soc_pct > min_soc_pct:
            demand = grid_import_w + battery_power_w
            if demand > 0:
                # §10.36.11/§10.36.12: NOM is NOM — the live house demand decides
                # how much is discharged, not the planned (forecast) power.
                return DispatchPlan(
                    "discharge",
                    min(max_discharge_w, demand, MAX_BATTERY_POWER_W),
                    "high_price_no_solar_reduce_import",
                )
        if discharge_mode == "export" and (
            soc_pct > export_reserve_soc_pct
            # Price-aware export below the reserve (§10.16): the planner flagged the
            # slot because its net sale price still clears stored value + min profit.
            or (slot.get("export_below_reserve_ok") is True and soc_pct > min_soc_pct)
        ):
            return DispatchPlan(
                "discharge", min(power, max_discharge_w, MAX_BATTERY_POWER_W), "planned_export"
            )
    if power < 0 and soc_pct < 100 and max_charge_w > 0:
        source = slot.get("charge_source")
        if source == "solar":
            if pv_power_w is None or not math.isfinite(pv_power_w) or pv_power_w <= 0:
                return DispatchPlan("idle", 0.0, "planned_solar_production_unavailable")
            surplus = -(grid_import_w + battery_power_w)
            if surplus <= 0:
                return DispatchPlan("idle", 0.0, "planned_solar_surplus_unavailable")
            return DispatchPlan(
                "charge",
                min(-power, max_charge_w, surplus, pv_power_w, MAX_BATTERY_POWER_W),
                "pv_surplus_reduce_export",
            )
        if source == "grid":
            return DispatchPlan(
                "charge", min(-power, max_charge_w, MAX_BATTERY_POWER_W), "planned_grid_charge"
            )
    return DispatchPlan("idle", 0.0, "planned_idle_or_limit")


def forecast_quarters(
    forecast: list[tuple[datetime, float]], now: datetime
) -> list[tuple[datetime, float]]:
    """Select full future quarters, rejecting gaps and unsupported resolutions."""
    future = [(start, price) for start, price in forecast if start > now]
    if len(future) < 2 or len(future) > 200:
        return []
    if any(
        later[0].timestamp() - earlier[0].timestamp() != 900
        for earlier, later in zip(future, future[1:], strict=False)
    ):
        return []
    if (future[0][0] - now).total_seconds() > 900:
        return []
    return future


def forecast_quarters_with_current(
    forecast: list[tuple[datetime, float]], now: datetime
) -> list[tuple[datetime, float, float]]:
    """Return the active price interval and future quarters with their remaining duration."""
    future = [(start, price) for start, price in forecast if start > now]
    if not future or len(future) > 200:
        return []
    if any(
        later[0].timestamp() - earlier[0].timestamp() != 900
        for earlier, later in zip(future, future[1:], strict=False)
    ):
        return []
    if future[0][0].timestamp() - now.timestamp() > 900:
        return []
    previous = [(start, price) for start, price in forecast if start <= now]
    if not previous:
        if len(future) < 2:
            return []
        return [(start, price, 0.25) for start, price in future]
    start, price = previous[-1]
    remaining = 900 - (now.timestamp() - start.timestamp())
    if remaining <= 0 or abs(future[0][0].timestamp() - start.timestamp() - 900) > 1e-6:
        return []
    return [(start, price, remaining / 3600)] + [
        (future_start, future_price, 0.25) for future_start, future_price in future[:199]
    ]


def plan_quarters(
    prices: list[float],
    *,
    capacity_kwh: float,
    initial_soc_pct: float,
    min_soc_pct: float,
    max_power_w: float,
    efficiency: float,
    min_profit_eur_per_kwh: float,
    export_tax_eur_per_kwh: float,
    house_load_w: float = 0.0,
    replenish_to_soc_pct: float | None = None,
    initial_value_eur_per_kwh: float | None = None,
    export_taxes_eur_per_kwh: list[float] | None = None,
    solar_kwh: list[float] | None = None,
    durations_hours: list[float] | None = None,
    use_power_efficiency: bool = False,
    export_reserve_soc_pct: float | None = None,
    house_forecast_w: list[float | None] | None = None,
    nom_charge_min_surplus_w: float = 0.0,
    nom_discharge_min_demand_w: float = 0.0,
) -> QuarterPlan:
    """Optimize complete, nonoverlapping grid cycles with estimated efficiency.

    Each cycle has contiguous charge and discharge blocks and returns to the
    starting SOC. If starting below the minimum, the first cycle replenishes the
    deficit and ends at the minimum. Existing inventory can be discharged across a
    bounded set of levels between subsequent cycles. Solar surplus is valued at the
    forgone export price.
    """
    numbers = (
        *prices,
        capacity_kwh,
        initial_soc_pct,
        min_soc_pct,
        max_power_w,
        efficiency,
        min_profit_eur_per_kwh,
        export_tax_eur_per_kwh,
        house_load_w,
        *(value for value in (initial_value_eur_per_kwh,) if value is not None),
        *(export_taxes_eur_per_kwh or ()),
        *(solar_kwh or ()),
        *(durations_hours or ()),
        *(value for value in (export_reserve_soc_pct,) if value is not None),
        *(value for value in (replenish_to_soc_pct,) if value is not None),
        *(value for value in (house_forecast_w or ()) if value is not None),
        nom_charge_min_surplus_w,
        nom_discharge_min_demand_w,
    )
    if (
        not all(math.isfinite(value) for value in numbers)
        or capacity_kwh <= 0
        or not 0 <= min_soc_pct <= 100
        or not 0 <= initial_soc_pct <= 100
        or max_power_w <= 0
        or not 0 < efficiency <= 1
        or min_profit_eur_per_kwh < 0
        or export_tax_eur_per_kwh < 0
        or house_load_w < 0
        or len(prices) > 200
        or (export_reserve_soc_pct is not None and not min_soc_pct <= export_reserve_soc_pct <= 100)
        or (
            replenish_to_soc_pct is not None
            and not min_soc_pct <= replenish_to_soc_pct <= 100
        )
        or (
            solar_kwh is not None
            and (len(solar_kwh) != len(prices) or any(v < 0 for v in solar_kwh))
        )
        or (
            durations_hours is not None
            and (
                len(durations_hours) != len(prices)
                or any(not 0 < duration <= 0.25 for duration in durations_hours)
            )
        )
        or (
            export_taxes_eur_per_kwh is not None
            and (
                len(export_taxes_eur_per_kwh) != len(prices)
                or any(tax < 0 for tax in export_taxes_eur_per_kwh)
            )
        )
        or nom_charge_min_surplus_w < 0
        or nom_discharge_min_demand_w < 0
        or (
            house_forecast_w is not None
            and (
                len(house_forecast_w) != len(prices)
                or any(
                    value is not None and (not math.isfinite(value) or value < 0)
                    for value in house_forecast_w
                )
            )
        )
    ):
        raise ValueError("Invalid quarter planner inputs")

    count = len(prices)
    input_per_slot = max_power_w / 4000
    # §10.26/§10.28: front-load preference for grid charging. The DP compares
    # cycles on an adjusted gain: gain minus a lateness premium of up to
    # FRONTLOAD_WILLINGNESS_EUR_PER_KWH per charged kWh (0 = earliest slot,
    # 1 = latest). So among profitable cycles the planner prefers charge blocks
    # that start earlier — accepting up to 1 cent/kWh of real loss for
    # earliness — and, via the tiny tie-break bonus, shorter (higher-power)
    # blocks. The min-profit gate still uses the REAL gain, so an actually
    # loss-making cycle is never planned. Rationale (user, 2026-12-08): DLB can
    # cap the charge power at execution (heat pump on a phase); charging early
    # at max power keeps any such shortfall inside the cheap window instead of
    # pushing it into expensive hours.
    frontload_eur_per_slot = 1e-9
    frontload_willingness = 0.01

    def frontload_penalty(buy_start: int, buy_end: int, bought_kwh: float, span: int) -> float:
        # Lateness is measured within the pre-sell window (span = sell_start), so
        # the premium between the earliest and the latest possible charge block
        # reaches the full willingness (0.01 €/kWh charged).
        lateness = (buy_start + buy_end - 1) / 2 / max(span, 1)
        return frontload_willingness * lateness * bought_kwh
    if not count:
        return QuarterPlan((0.0,) * count, (initial_soc_pct,) * count, 0.0)
    # §10.35: the deficit is replenished up to `replenish_to_soc_pct` (the export
    # reserve in 2027 mode) instead of only min_soc, so a safety margin is kept.
    replenish_to = (
        min_soc_pct
        if replenish_to_soc_pct is None
        else min(max(replenish_to_soc_pct, min_soc_pct), 100.0)
    )
    deficit = capacity_kwh * max(0.0, replenish_to - initial_soc_pct) / 100
    available = capacity_kwh * max(0.0, initial_soc_pct - min_soc_pct) / 100
    max_discharge_efficiency = (
        inverter_efficiency(max_power_w) if use_power_efficiency else efficiency
    )
    efficiency_floor = 0.85 if use_power_efficiency else efficiency
    inventory_step = max(available / 10, input_per_slot / max_discharge_efficiency)
    levels = [0.0]
    if deficit > 0:
        levels.append(-deficit)
    if initial_value_eur_per_kwh is not None and available > 0:
        levels.extend(
            min(available, inventory_step * index)
            for index in range(1, math.ceil(available / inventory_step) + 1)
        )
        if durations_hours is not None and durations_hours[0] < 0.25:
            partial_level = min(
                available, max_power_w * durations_hours[0] / 1000 / max_discharge_efficiency
            )
            levels = sorted(set([*levels, partial_level]))
    initial_headroom = capacity_kwh * (100 - initial_soc_pct) / 100
    headrooms = [initial_headroom + level for level in levels]
    estimated_work = (
        count
        * (count + 1)
        // 2
        * (
            sum(
                min(count, math.ceil(headroom / (input_per_slot * efficiency_floor))) ** 2
                for headroom in headrooms
            )
            + len(levels) ** 2
        )
    )
    if estimated_work > MAX_PLANNER_WORK:
        raise ValueError("Quarter planner exceeds work limit")
    prefix = [0.0]
    hours = durations_hours or [0.25] * count
    hour_prefix = [0.0]
    for price, duration in zip(prices, hours, strict=True):
        hour_prefix.append(hour_prefix[-1] + duration)
        prefix.append(prefix[-1] + price * duration)
    tax_prefix = [0.0]
    taxes = export_taxes_eur_per_kwh or [export_tax_eur_per_kwh] * count
    for tax, duration in zip(taxes, hours, strict=True):
        tax_prefix.append(tax_prefix[-1] + tax * duration)
    solar_prefix = [0.0]
    solar_cost_prefix = [0.0]
    solar_cell_prefix = [0.0]
    charge_cell_prefix = [0.0]
    # Per-slot house demand from the forecast; house_load_w is only the fallback
    # *value* for slots whose prediction is unknown, and for per-slot solar power
    # in W. A provided-but-None house entry means the prediction is unknown for
    # that slot (house_known=False) and the NOM gates stay off.
    house_w = []
    house_known = []
    for index in range(count):
        if house_forecast_w is not None and house_forecast_w[index] is None:
            house_w.append(house_load_w)
            house_known.append(False)
        else:
            house_w.append(
                house_forecast_w[index] if house_forecast_w is not None else house_load_w
            )
            house_known.append(True)
    solar_w = [
        solar_kwh[index] * 1000 / hours[index] if solar_kwh is not None else 0.0
        for index in range(count)
    ]
    # Price-aware export below the reserve (docs/planner.md §10.16): a slot whose
    # net sale price still clears stored value + min profit may export even below
    # the export reserve, because NOM alone cannot absorb the whole battery there.
    # Only the top few qualifying slots (by net sale price) are eligible, so the DP
    # does not evaluate below-reserve sell blocks for every high-price slot.
    export_floor = (
        initial_value_eur_per_kwh + min_profit_eur_per_kwh
        if initial_value_eur_per_kwh is not None
        else None
    )
    if export_floor is not None:
        export_ok_slots = set(
            sorted(
                (
                    index
                    for index in range(count)
                    if prices[index] - taxes[index] + 1e-9 >= export_floor
                ),
                key=lambda index: (-(prices[index] - taxes[index]), index),
            )[: max(4, count // 20)]
        )
    else:
        export_ok_slots = set()

    def export_below_reserve_ok(index: int) -> bool:
        return index in export_ok_slots
    solar_surplus = []
    for index in range(count):
        # NOM-charge gate: solar surplus usable for charging is zero when the
        # prediction is missing or the predicted surplus does not exceed the threshold.
        if (
            solar_kwh is None
            or not house_known[index]
            or solar_w[index] - house_w[index] <= nom_charge_min_surplus_w
        ):
            energy = 0.0
        else:
            energy = min(
                max(0.0, solar_kwh[index] - house_w[index] * hours[index] / 1000),
                max_power_w * hours[index] / 1000,
            )
        solar_surplus.append(energy)
        solar_prefix.append(solar_prefix[-1] + energy)
        solar_cost_prefix.append(solar_cost_prefix[-1] + energy * (prices[index] - taxes[index]))
        solar_power = energy * 1000 / hours[index]
        solar_efficiency = (
            inverter_efficiency(solar_power, pv_share=1.0) if use_power_efficiency else efficiency
        )
        solar_cell_prefix.append(solar_cell_prefix[-1] + energy * solar_efficiency)
        input_energy = max_power_w * hours[index] / 1000
        charge_efficiency = (
            inverter_efficiency(max_power_w, pv_share=min(1.0, energy / input_energy))
            if use_power_efficiency
            else efficiency
        )
        charge_cell_prefix.append(charge_cell_prefix[-1] + input_energy * charge_efficiency)

    def charge_cell_energy(start: int, end: int, power_w: float) -> float:
        if not use_power_efficiency:
            return power_w * (hour_prefix[end] - hour_prefix[start]) / 1000 * efficiency
        if solar_kwh is None:
            return (
                power_w
                * (hour_prefix[end] - hour_prefix[start])
                / 1000
                * inverter_efficiency(power_w)
            )
        return sum(
            power_w
            * hours[index]
            / 1000
            * inverter_efficiency(
                power_w,
                pv_share=min(1.0, solar_surplus[index] / (power_w * hours[index] / 1000)),
            )
            for index in range(start, end)
        )

    def discharge_cell_energy(start: int, end: int, power_w: float) -> float:
        effective = inverter_efficiency(power_w) if use_power_efficiency else efficiency
        return power_w * (hour_prefix[end] - hour_prefix[start]) / 1000 / effective

    def solar_cell_energy(start: int, end: int, fraction: float) -> float:
        if not use_power_efficiency:
            return (solar_prefix[end] - solar_prefix[start]) * fraction * efficiency
        return sum(
            solar_surplus[index]
            * fraction
            * inverter_efficiency(
                solar_surplus[index] * fraction * 1000 / hours[index], pv_share=1.0
            )
            for index in range(start, end)
        )

    def solve_level(target: float, maximum: float, maximum_energy: float, energy_at) -> float:
        if target >= maximum_energy - 1e-12:
            return maximum
        low, high = 0.0, maximum
        candidate = maximum * target / maximum_energy
        for _ in range(40):
            actual = energy_at(candidate)
            if abs(actual - target) <= max(1e-12, abs(target) * 1e-10):
                return candidate
            if actual < target:
                low = candidate
            else:
                high = candidate
            estimate = candidate * target / actual if actual > 0 else (low + high) / 2
            candidate = estimate if low < estimate < high else (low + high) / 2
        return (low + high) / 2

    @lru_cache(maxsize=16_384)
    def charge_power(start: int, end: int, stored: float) -> float:
        if not use_power_efficiency:
            return stored / efficiency * 1000 / (hour_prefix[end] - hour_prefix[start])
        return solve_level(
            stored,
            max_power_w,
            charge_cell_prefix[end] - charge_cell_prefix[start],
            lambda power: charge_cell_energy(start, end, power),
        )

    @lru_cache(maxsize=16_384)
    def discharge_power(start: int, end: int, stored: float) -> float:
        if not use_power_efficiency:
            return stored * efficiency * 1000 / (hour_prefix[end] - hour_prefix[start])
        maximum_energy = (
            max_power_w * (hour_prefix[end] - hour_prefix[start]) / 1000 / max_discharge_efficiency
        )
        return solve_level(
            stored,
            max_power_w,
            maximum_energy,
            lambda power: discharge_cell_energy(start, end, power),
        )

    @lru_cache(maxsize=16_384)
    def solar_fraction(start: int, end: int, stored: float) -> float:
        if not use_power_efficiency:
            return stored / efficiency / (solar_prefix[end] - solar_prefix[start])
        return solve_level(
            stored,
            1.0,
            solar_cell_prefix[end] - solar_cell_prefix[start],
            lambda fraction: solar_cell_energy(start, end, fraction),
        )

    @lru_cache(maxsize=16_384)
    def sale_limit(start: int, end: int, state: int) -> float:
        baseline_soc = initial_soc_pct - levels[state] / capacity_kwh * 100
        if export_reserve_soc_pct is None or baseline_soc + 1e-9 >= export_reserve_soc_pct:
            return max_power_w
        return min(
            max_power_w,
            *(
                # Price-aware export below the reserve (§10.16) takes precedence
                # over the NOM-discharge gate: no NOM sale where the prediction is
                # missing or the predicted demand does not exceed the threshold.
                max_power_w
                if export_below_reserve_ok(index)
                else 0.0
                if not house_known[index] or house_w[index] <= nom_discharge_min_demand_w
                else max(0.0, house_w[index] - solar_w[index])
                for index in range(start, end)
            ),
        )

    @lru_cache(maxsize=16_384)
    def sale_price(start: int, end: int, discharge_w: float) -> float:
        block_hours = hour_prefix[end] - hour_prefix[start]
        if solar_kwh is None:
            house_kwh = sum(house_w[index] * hours[index] for index in range(start, end)) / 1000
            export_share = max(0.0, 1 - house_kwh / (discharge_w * block_hours / 1000))
            return (
                prefix[end] - prefix[start] - (tax_prefix[end] - tax_prefix[start]) * export_share
            ) / block_hours
        return (
            sum(
                hours[index]
                * (
                    prices[index]
                    - taxes[index]
                    * max(
                        0.0,
                        1
                        - max(0.0, house_w[index] * hours[index] / 1000 - solar_kwh[index])
                        / (discharge_w * hours[index] / 1000),
                    )
                )
                for index in range(start, end)
            )
            / block_hours
        )

    @lru_cache(maxsize=16_384)
    def purchase_price(start: int, end: int, charge_w: float) -> float:
        block_hours = hour_prefix[end] - hour_prefix[start]
        if solar_kwh is None:
            return (prefix[end] - prefix[start]) / block_hours
        return (
            sum(
                hours[index]
                * (
                    prices[index]
                    - taxes[index]
                    * min(
                        1.0,
                        max(0.0, solar_kwh[index] - house_w[index] * hours[index] / 1000)
                        / (charge_w * hours[index] / 1000),
                    )
                )
                for index in range(start, end)
            )
            / block_hours
        )

    best = [[0.0] * (count + 1)] + [[-math.inf] * (count + 1) for _ in levels[1:]]
    # Real (unpenalized) profit of the adjusted-best plan, for reporting; the DP
    # compares on `best` (front-load adjusted, §10.28) but reports `real_profit`.
    real_profit = [[0.0] * (count + 1)] + [[-math.inf] * (count + 1) for _ in levels[1:]]
    choices: list[list[tuple | None]] = [[None] * (count + 1) for _ in levels]
    for end in range(1, count + 1):
        for state, headroom in enumerate(headrooms):
            best[state][end] = best[state][end - 1]
            real_profit[state][end] = real_profit[state][end - 1]
            if headroom <= 0 or (deficit > 0 and state == 0):
                continue
            max_blocks = min(
                count,
                math.ceil((headroom + deficit) / (input_per_slot * efficiency_floor))
                + int(durations_hours is not None and any(duration < 0.25 for duration in hours)),
            )
            for sell_count in range(1, min(max_blocks, end - 1) + 1):
                sell_start = end - sell_count
                max_sale_power = sale_limit(sell_start, end, state)
                if max_sale_power <= 0:
                    continue
                for buy_end in range(1, sell_start + 1):
                    for buy_count in range(1, min(max_blocks, buy_end) + 1):
                        buy_start = buy_end - buy_count
                        predecessors = [(state, 0.0)]
                        if deficit > 0 and state == 1:
                            predecessors.append((0, deficit))
                        for previous_state, recovery in predecessors:
                            if best[previous_state][buy_start] == -math.inf:
                                continue
                            stored = min(
                                headroom,
                                charge_cell_prefix[buy_end] - charge_cell_prefix[buy_start]
                                - recovery,
                                discharge_cell_energy(sell_start, end, max_sale_power),
                            )
                            if stored > 1e-12:
                                discharge_w = discharge_power(sell_start, end, stored)
                                charge_w = charge_power(buy_start, buy_end, stored + recovery)
                                sold = (
                                    discharge_w
                                    * (hour_prefix[end] - hour_prefix[sell_start])
                                    / 1000
                                )
                                bought = (
                                    charge_w
                                    * (hour_prefix[buy_end] - hour_prefix[buy_start])
                                    / 1000
                                )
                                gain = (
                                    sale_price(sell_start, end, discharge_w) * sold
                                    - purchase_price(buy_start, buy_end, charge_w) * bought
                                )
                                # §10.35: the safety top-up (recovery) stays a real
                                # cost in `gain`, but is excluded from the margin gate
                                # (only in reserve mode) so it never blocks a
                                # profitable round trip.
                                gate_gain = gain
                                if recovery > 0 and replenish_to_soc_pct is not None:
                                    gate_gain += (
                                        purchase_price(buy_start, buy_end, charge_w)
                                        * recovery
                                        / efficiency
                                    )
                                if gate_gain / sold + 1e-12 >= min_profit_eur_per_kwh:
                                    # §10.28: compare on the front-load-adjusted gain.
                                    # §10.35: compare on gate_gain (safety top-up
                                    # excluded); real_profit keeps the real gain.
                                    profit = (
                                        best[previous_state][buy_start]
                                        + gate_gain
                                        - frontload_penalty(buy_start, buy_end, bought, sell_start)
                                        + frontload_eur_per_slot
                                        * (2 * count - buy_start - buy_count)
                                    )
                                    if profit > best[state][end] + 1e-12:
                                        best[state][end] = profit
                                        real_profit[state][end] = (
                                            real_profit[previous_state][buy_start] + gain
                                        )
                                        choices[state][end] = (
                                            "cycle",
                                            buy_start,
                                            buy_end,
                                            sell_start,
                                            stored,
                                            charge_w,
                                            discharge_w,
                                            previous_state,
                                        )
                            solar_energy = solar_prefix[buy_end] - solar_prefix[buy_start]
                            if solar_energy <= 0:
                                continue
                            solar_stored = min(
                                headroom,
                                solar_cell_prefix[buy_end]
                                - solar_cell_prefix[buy_start]
                                - recovery,
                                discharge_cell_energy(sell_start, end, max_sale_power),
                            )
                            if solar_stored <= 1e-12:
                                continue
                            solar_discharge = discharge_power(sell_start, end, solar_stored)
                            fraction = solar_fraction(buy_start, buy_end, solar_stored + recovery)
                            solar_sold = (
                                solar_discharge
                                * (hour_prefix[end] - hour_prefix[sell_start])
                                / 1000
                            )
                            solar_purchase = (
                                solar_cost_prefix[buy_end] - solar_cost_prefix[buy_start]
                            ) / solar_energy
                            solar_gain = (
                                sale_price(sell_start, end, solar_discharge) * solar_sold
                                - solar_purchase * solar_energy * fraction
                            )
                            # §10.35: same gate-only exclusion of the safety top-up
                            # as the grid cycle above; `solar_gain` stays real.
                            solar_gate_gain = solar_gain
                            if recovery > 0 and replenish_to_soc_pct is not None:
                                solar_gate_gain += solar_purchase * recovery
                            if solar_gate_gain / solar_sold + 1e-12 < min_profit_eur_per_kwh:
                                continue
                            solar_profit = (
                                best[previous_state][buy_start]
                                + solar_gain
                                - frontload_penalty(buy_start, buy_end, solar_energy, sell_start)
                                + frontload_eur_per_slot * (2 * count - buy_start - buy_count)
                            )
                            if solar_profit > best[state][end] + 1e-12:
                                best[state][end] = solar_profit
                                real_profit[state][end] = (
                                    real_profit[previous_state][buy_start] + solar_gain
                                )
                                choices[state][end] = (
                                    "solar_cycle",
                                    buy_start,
                                    buy_end,
                                    sell_start,
                                    solar_stored,
                                    fraction,
                                    solar_discharge,
                                    previous_state,
                                )

        if initial_value_eur_per_kwh is not None and deficit == 0:
            for state, level in enumerate(levels[1:], start=1):
                for previous_state in range(state):
                    stored = level - levels[previous_state]
                    min_slots = math.ceil(
                        stored * max_discharge_efficiency / input_per_slot - 1e-12
                    )
                    for sell_count in range(min_slots, end + 1):
                        sell_start = end - sell_count
                        max_sale_power = sale_limit(sell_start, end, state)
                        if (
                            max_sale_power <= 0
                            or discharge_cell_energy(sell_start, end, max_sale_power) + 1e-9
                            < stored
                        ):
                            continue
                        discharge_w = discharge_power(sell_start, end, stored)
                        sold = discharge_w * (hour_prefix[end] - hour_prefix[sell_start]) / 1000
                        gain = (
                            sale_price(sell_start, end, discharge_w) * sold
                            - stored * initial_value_eur_per_kwh
                        )
                        margin = gain / sold
                        if margin + 1e-12 < min_profit_eur_per_kwh:
                            continue
                        profit = best[previous_state][sell_start] + gain
                        if profit > best[state][end] + 1e-12:
                            best[state][end] = profit
                            real_profit[state][end] = real_profit[previous_state][sell_start] + gain
                            choices[state][end] = (
                                "initial",
                                sell_start,
                                stored,
                                previous_state,
                                discharge_w,
                            )

    def peak_plan() -> tuple[list[float], list[str], float] | None:
        """Peak-first candidate (docs/planner.md §10.6).

        Up to MAX_PEAK_SEEDS local price maxima are treated as discharge peaks;
        each peak is sourced from the cheapest earlier charge slots, so one
        charge block may feed several peaks and one peak may use several charge
        blocks. The peak loop runs in chronological and in price order; the
        better result wins.
        """

        if count < 2:
            return None
        eff = efficiency
        full_price = [prices[index] - taxes[index] for index in range(count)]
        purchase_floor = min(prices)
        separation = max(4, count // 10)
        seeds: list[int] = []
        for index in sorted(range(count), key=lambda i: (-full_price[i], i)):
            if full_price[index] - purchase_floor < min_profit_eur_per_kwh + 1e-12:
                break
            left = full_price[index - 1] if index > 0 else -math.inf
            right = full_price[index + 1] if index + 1 < count else -math.inf
            if not (full_price[index] > left and full_price[index] >= right):
                continue
            if all(abs(index - seed) >= separation for seed in seeds):
                seeds.append(index)
            if len(seeds) >= MAX_PEAK_SEEDS:
                break
        if not seeds:
            return None

        def soc_after(powers_list: list[float]) -> list[float]:
            stored = capacity_kwh * initial_soc_pct / 100
            after = []
            for index in range(count):
                power = powers_list[index]
                if power < 0:
                    stored += -power * eff * hours[index] / 1000
                elif power > 0:
                    stored -= power / eff * hours[index] / 1000
                after.append(stored / capacity_kwh * 100)
            return after

        def soc_before(powers_list: list[float]) -> list[float]:
            after = soc_after(powers_list)
            return [initial_soc_pct, *after[:-1]]

        def sale_cap_at(index: int, soc_pct: float) -> float:
            if export_reserve_soc_pct is None or soc_pct + 1e-9 >= export_reserve_soc_pct:
                return max_power_w
            if export_below_reserve_ok(index):
                return max_power_w
            if not house_known[index] or house_w[index] <= nom_discharge_min_demand_w:
                return 0.0
            return min(max_power_w, max(0.0, house_w[index] - solar_w[index]))

        def slot_sale_price(index: int, discharge_w: float) -> float:
            if discharge_w <= 0:
                return 0.0
            if solar_kwh is None:
                export_share = max(0.0, 1.0 - house_w[index] / discharge_w)
            else:
                house_kwh = house_w[index] * hours[index] / 1000
                export_share = max(
                    0.0,
                    1.0
                    - max(0.0, house_kwh - solar_kwh[index])
                    / (discharge_w * hours[index] / 1000),
                )
            return prices[index] - taxes[index] * export_share

        def attempt(seed_order: list[int]) -> tuple[list[float], list[str], float]:
            """Run the peak loop in the given seed order."""

            peak_powers = [0.0] * count
            peak_sources = ["none"] * count
            used: set[int] = set()
            for seed in seed_order:
                if seed in used or peak_powers[seed] != 0:
                    continue
                low = high = seed
                window_floor = max(
                    full_price[seed] - min_profit_eur_per_kwh,
                    purchase_floor + min_profit_eur_per_kwh,
                )
                while (
                    low - 1 >= 0
                    and peak_powers[low - 1] == 0
                    and low - 1 not in used
                    and full_price[low - 1] >= window_floor - 1e-12
                ):
                    low -= 1
                while (
                    high + 1 < count
                    and peak_powers[high + 1] == 0
                    and high + 1 not in used
                    and full_price[high + 1] >= window_floor - 1e-12
                ):
                    high += 1
                used.update(range(low, high + 1))
                before = soc_before(peak_powers)
                existing = (
                    max(0.0, (before[low] - min_soc_pct) / 100 * capacity_kwh)
                    if initial_value_eur_per_kwh is not None
                    else 0.0
                )
                # Candidate discharge slots, highest price first. Sellable energy
                # is the existing inventory (only when it has a value) plus what
                # can still be charged into the free room above the current SOC.
                max_sell_stored = existing + (100.0 - before[low]) / 100 * capacity_kwh
                candidates = sorted(range(low, high + 1), key=lambda j: (-full_price[j], j))
                sold: list[tuple[int, float]] = []
                sold_ac = 0.0
                for index in candidates:
                    if sold_ac >= max_sell_stored * eff - 1e-9:
                        break
                    if peak_powers[index] != 0:
                        continue
                    before = soc_before(peak_powers)
                    cap = min(max_power_w, sale_cap_at(index, before[index]))
                    if cap <= 0:
                        continue
                    power = min(cap, (max_sell_stored * eff - sold_ac) * 1000 / hours[index])
                    if power <= 1e-9:
                        continue
                    sold.append((index, power))
                    sold_ac += power * hours[index] / 1000
                # Shrink-to-fit: source the sold energy from the cheapest earlier
                # slots; drop the lowest-priced sale while the margin does not
                # clear or the SOC bounds would be violated.
                while sold:
                    sold_ac = sum(power * hours[index] / 1000 for index, power in sold)
                    need_ac = max(0.0, sold_ac / eff - existing) / eff
                    tentative: list[tuple[int, float, str, float]] = []
                    opportunities: list[tuple[float, int, float, str]] = []
                    for index in range(low):
                        if peak_powers[index] != 0:
                            continue
                        ac_cap = max_power_w * hours[index] / 1000
                        opportunities.append((prices[index], index, ac_cap, "grid"))
                        if solar_surplus[index] > 0:
                            opportunities.append(
                                (
                                    prices[index] - taxes[index],
                                    index,
                                    min(solar_surplus[index], ac_cap),
                                    "solar",
                                )
                            )
                    # §10.28: source the sold energy from the EARLIEST slots first,
                    # accepting up to 1 cent/kWh higher real cost for earlier
                    # charging (effective cost = real cost + willingness * lateness
                    # within the pre-peak window); the real cost stays in the
                    # accounting and margin gates.
                    opportunities.sort(
                        key=lambda item: (
                            item[0] + frontload_willingness * item[1] / max(seed, 1),
                            item[1],
                        )
                    )
                    # §10.17: a charge opportunity must at least be able to clear the
                    # margin against the peak's own sale price on the round trip;
                    # otherwise the blended gain/sold check would let cheap existing
                    # inventory mask a loss-making marginal charge.
                    max_source_cost = (full_price[seed] - min_profit_eur_per_kwh) * eff * eff
                    for cost, index, ac_max, kind in opportunities:
                        if need_ac <= 1e-9:
                            break
                        if cost > max_source_cost + 1e-12:
                            continue
                        if peak_powers[index] != 0:
                            continue
                        # A charge at `index` raises the SOC on the whole tail;
                        # clamp to the room that keeps the tail <= 100 %.
                        tail_max = max(soc_after(peak_powers)[index:])
                        ac_room = max(0.0, (100.0 - tail_max) / 100 * capacity_kwh / eff)
                        ac = min(need_ac, ac_max, ac_room)
                        if ac <= 1e-9:
                            continue
                        power = min(max_power_w, ac * 1000 / hours[index])
                        old_power = peak_powers[index]
                        old_source = peak_sources[index]
                        peak_powers[index] = -power
                        peak_sources[index] = kind
                        if max(soc_after(peak_powers)[index:]) > 100 + 1e-9:
                            peak_powers[index] = old_power
                            peak_sources[index] = old_source
                            continue
                        tentative.append((index, old_power, old_source, cost))
                        need_ac -= power * hours[index] / 1000
                    for index, power in sold:
                        peak_powers[index] = power
                    after = soc_after(peak_powers)
                    revenue = sum(
                        slot_sale_price(index, power) * power * hours[index] / 1000
                        for index, power in sold
                    )
                    stored_used = sold_ac / eff
                    existing_used = (
                        min(existing, stored_used)
                        if initial_value_eur_per_kwh is not None
                        else 0.0
                    )
                    charge_cost = sum(
                        -peak_powers[index] * hours[index] / 1000 * cost
                        for index, _, _, cost in tentative
                    )
                    gain = (
                        revenue
                        - existing_used * (initial_value_eur_per_kwh or 0.0)
                        - charge_cost
                    )
                    if (
                        sold_ac > 1e-9
                        and gain / sold_ac + 1e-12 >= min_profit_eur_per_kwh
                        and min(after) >= min_soc_pct - 1e-9
                        and max(after) <= 100 + 1e-9
                    ):
                        break
                    for index, _ in sold:
                        peak_powers[index] = 0.0
                    for index, old_power, old_source, _ in tentative:
                        peak_powers[index] = old_power
                        peak_sources[index] = old_source
                    sold.pop()
            after = soc_after(peak_powers)
            revenue = 0.0
            purchase = 0.0
            for index in range(count):
                power = peak_powers[index]
                ac = power * hours[index] / 1000
                if power > 0:
                    revenue += slot_sale_price(index, power) * ac
                elif power < 0:
                    cost = (
                        prices[index] - taxes[index]
                        if peak_sources[index] == "solar"
                        else prices[index]
                    )
                    purchase += cost * -ac
            drawn = max(0.0, (initial_soc_pct - after[-1]) / 100 * capacity_kwh)
            if initial_value_eur_per_kwh is not None:
                purchase += drawn * initial_value_eur_per_kwh
            return peak_powers, peak_sources, revenue - purchase

        chronological = attempt(sorted(seeds))
        by_price = attempt(sorted(seeds, key=lambda s: (-full_price[s], s)))
        return max((chronological, by_price), key=lambda candidate: candidate[2])

    powers = [0.0] * count
    charge_sources = ["none"] * count
    cursor = count
    state = max(range(len(levels)), key=lambda level: best[level][count])
    profit_adjusted = best[state][count]
    profit = real_profit[state][count]
    while cursor:
        choice = choices[state][cursor]
        if choice is None:
            cursor -= 1
            continue
        if choice[0] == "initial":
            _, sell_start, stored, previous_state, discharge_w = choice
            for index in range(sell_start, cursor):
                powers[index] = discharge_w
            cursor = sell_start
            state = previous_state
            continue
        (
            _,
            buy_start,
            buy_end,
            sell_start,
            stored,
            charge_parameter,
            discharge_w,
            previous_state,
        ) = choice
        if choice[0] == "solar_cycle":
            fraction = charge_parameter
            for index in range(buy_start, buy_end):
                powers[index] = -solar_surplus[index] * fraction * 1000 / hours[index]
                if powers[index] < 0:
                    charge_sources[index] = "solar"
        else:
            charge_w = charge_parameter
            for index in range(buy_start, buy_end):
                powers[index] = -charge_w
                charge_sources[index] = "grid"
        for index in range(sell_start, cursor):
            powers[index] = discharge_w
        cursor = buy_start
        state = previous_state

    strategy = "dp"
    peak = peak_plan()
    # §10.28: the peak strategy is compared on the front-load-adjusted DP profit,
    # so on equal real profit the (front-loaded) DP wins; the reported profit is
    # always the real one.
    if peak is not None and peak[2] > profit_adjusted + 1e-9:
        powers = peak[0]
        charge_sources = peak[1]
        profit = peak[2]
        strategy = "peak"

    boosted: dict[int, float] = {}

    def boost_terminal_slots() -> None:
        """Run goal-reaching blocks at max power.

        docs/planner.md §10.7/§10.23/§10.26: a discharge block ending at min SOC
        gets its final slot set to the maximum power outright (capped by the
        sale limit for discharge below the export reserve). A grid charge block
        ending at 100 % gets its *whole* block set to max power (§10.26): the
        profitable window is then charged as early and as fast as possible, so
        a shortfall (phase limits, BMS cutoff) can still be topped up later in
        the window at still-acceptable prices. This also applies to single-slot
        blocks. No energy is moved from other blocks — the hardware cutoff (BMS
        / the execution-time SOC gates) does the fine-tuning, so commanding max
        power is the best guarantee of actually reaching the goal; the running
        stored energy is clamped to the goal at every boosted slot (boosted[i]).
        """

        before = []
        after = []
        stored = capacity_kwh * initial_soc_pct / 100
        for index in range(count):
            before.append(stored / capacity_kwh * 100)
            power = powers[index]
            if power < 0:
                stored += -power * efficiency * hours[index] / 1000
            elif power > 0:
                stored -= power / efficiency * hours[index] / 1000
            after.append(stored / capacity_kwh * 100)
        index = 0
        while index < count:
            if powers[index] == 0:
                index += 1
                continue
            end = index
            while (
                end + 1 < count
                and powers[end + 1] != 0
                and (powers[end + 1] > 0) == (powers[index] > 0)
            ):
                end += 1
            target = None
            if powers[index] < 0 and charge_sources[index] == "grid" and after[end] >= 100 - 1e-6:
                # §10.26: the whole goal-reaching charge block runs at max power,
                # not only its terminal slot; the running stored energy is clamped
                # at 100 % for every slot of the block in the final loop below.
                for slot in range(index, end + 1):
                    powers[slot] = -max_power_w
                    boosted[slot] = 100.0
            elif powers[index] > 0 and after[end] <= min_soc_pct + 1e-6:
                boosted[end] = min_soc_pct
                soc_at_end = before[end]
                if export_reserve_soc_pct is None or soc_at_end + 1e-9 >= export_reserve_soc_pct:
                    cap = max_power_w
                elif export_below_reserve_ok(end):
                    cap = max_power_w
                elif not house_known[end] or house_w[end] <= nom_discharge_min_demand_w:
                    cap = 0.0
                else:
                    cap = min(max_power_w, max(0.0, house_w[end] - solar_w[end]))
                if cap > powers[end]:
                    target = cap
            if target is not None and powers[end] != target:
                # §10.23: set the terminal slot to the target power outright, also
                # for single-slot blocks; the running stored energy is clamped to
                # the goal in the final loop below (boosted[end]).
                powers[end] = target
            index = end + 1

    boost_terminal_slots()

    stored_kwh = capacity_kwh * initial_soc_pct / 100
    soc = []
    for index, (power, duration) in enumerate(zip(powers, hours, strict=True)):
        if power < 0:
            if use_power_efficiency:
                energy = -power * duration / 1000
                pv_share = min(1.0, solar_surplus[index] / energy)
                effective = inverter_efficiency(power, pv_share=pv_share)
            else:
                effective = efficiency
            stored_kwh += -power * effective * duration / 1000
        elif power > 0:
            effective = inverter_efficiency(power) if use_power_efficiency else efficiency
            stored_kwh -= power / effective * duration / 1000
        # §10.23/§10.26: a boosted slot commands max power, so the running stored
        # energy can overshoot the goal; clamp it there. Other slots (including an
        # initial SOC below min_soc) are untouched.
        if index in boosted:
            if power < 0:
                stored_kwh = min(stored_kwh, capacity_kwh)
            elif power > 0:
                stored_kwh = max(stored_kwh, capacity_kwh * min_soc_pct / 100)
        value = stored_kwh / capacity_kwh * 100
        if abs(value - min_soc_pct) < 1e-8:
            value = min_soc_pct
        elif abs(value - 100) < 1e-8:
            value = 100.0
        soc.append(value)
    return QuarterPlan(
        tuple(powers), tuple(soc), profit, tuple(charge_sources), strategy, export_floor
    )


def plan_quarters_marginal(
    prices: list[float],
    *,
    capacity_kwh: float,
    initial_soc_pct: float,
    min_soc_pct: float,
    max_power_w: float,
    efficiency: float,
    min_profit_eur_per_kwh: float,
    export_tax_eur_per_kwh: float,
    house_load_w: float = 0.0,
    replenish_to_soc_pct: float | None = None,
    initial_value_eur_per_kwh: float | None = None,
    export_taxes_eur_per_kwh: list[float] | None = None,
    solar_kwh: list[float] | None = None,
    durations_hours: list[float] | None = None,
    use_power_efficiency: bool = False,
    export_reserve_soc_pct: float | None = None,
    house_forecast_w: list[float | None] | None = None,
    nom_charge_min_surplus_w: float = 0.0,
    nom_discharge_min_demand_w: float = 0.0,
) -> QuarterPlan:
    """§10.36 per-quarter marginal planning (user, 2027-01-01).

    Instead of maximizing the total profit of contiguous charge/discharge
    blocks (the DP), every quarter is decided on its own price per kWh:

    - charge in *every* qualifying price dip (blocks need not be contiguous):
      a quarter qualifies when the best later sale price clears the purchase
      price plus the minimum profit, or when the safety top-up to
      `replenish_to_soc_pct` (§10.35) is still pending;
    - discharge in a quarter when its (blended NOM/export) sale price clears
      the average cost of the stored energy plus the minimum profit, up to the
      NOM demand cap or max power when export below the reserve is allowed
      (§10.16). Surplus from earlier charge blocks carries over via the SOC.

    Fixed one-way efficiency is used (the coordinator plans with that model).
    """
    numbers = (
        *prices,
        capacity_kwh,
        initial_soc_pct,
        min_soc_pct,
        max_power_w,
        efficiency,
        min_profit_eur_per_kwh,
        export_tax_eur_per_kwh,
        house_load_w,
        *(value for value in (initial_value_eur_per_kwh,) if value is not None),
        *(export_taxes_eur_per_kwh or ()),
        *(solar_kwh or ()),
        *(durations_hours or ()),
        *(value for value in (export_reserve_soc_pct,) if value is not None),
        *(value for value in (replenish_to_soc_pct,) if value is not None),
        *(value for value in (house_forecast_w or ()) if value is not None),
        nom_charge_min_surplus_w,
        nom_discharge_min_demand_w,
    )
    if (
        not all(math.isfinite(value) for value in numbers)
        or capacity_kwh <= 0
        or not 0 <= min_soc_pct <= 100
        or not 0 <= initial_soc_pct <= 100
        or max_power_w <= 0
        or not 0 < efficiency <= 1
        or min_profit_eur_per_kwh < 0
        or export_tax_eur_per_kwh < 0
        or house_load_w < 0
        or len(prices) > 200
        or (export_reserve_soc_pct is not None and not min_soc_pct <= export_reserve_soc_pct <= 100)
        or (
            replenish_to_soc_pct is not None
            and not min_soc_pct <= replenish_to_soc_pct <= 100
        )
        or (
            solar_kwh is not None
            and (len(solar_kwh) != len(prices) or any(v < 0 for v in solar_kwh))
        )
        or (
            durations_hours is not None
            and (
                len(durations_hours) != len(prices)
                or any(not 0 < duration <= 0.25 for duration in durations_hours)
            )
        )
        or (
            export_taxes_eur_per_kwh is not None
            and (
                len(export_taxes_eur_per_kwh) != len(prices)
                or any(tax < 0 for tax in export_taxes_eur_per_kwh)
            )
        )
        or nom_charge_min_surplus_w < 0
        or nom_discharge_min_demand_w < 0
        or (
            house_forecast_w is not None
            and (
                len(house_forecast_w) != len(prices)
                or any(
                    value is not None and (not math.isfinite(value) or value < 0)
                    for value in house_forecast_w
                )
            )
        )
    ):
        raise ValueError("Invalid quarter planner inputs")

    count = len(prices)
    if not count:
        return QuarterPlan((0.0,) * count, (initial_soc_pct,) * count, 0.0)
    hours = durations_hours or [0.25] * count
    taxes = export_taxes_eur_per_kwh or [export_tax_eur_per_kwh] * count
    house_w = []
    house_known = []
    for index in range(count):
        if house_forecast_w is not None and house_forecast_w[index] is None:
            house_w.append(house_load_w)
            house_known.append(False)
        else:
            house_w.append(
                house_forecast_w[index] if house_forecast_w is not None else house_load_w
            )
            house_known.append(True)
    solar_w = [
        solar_kwh[index] * 1000 / hours[index] if solar_kwh is not None else 0.0
        for index in range(count)
    ]
    solar_surplus = []
    for index in range(count):
        if (
            solar_kwh is None
            or not house_known[index]
            or solar_w[index] - house_w[index] <= nom_charge_min_surplus_w
        ):
            solar_surplus.append(0.0)
        else:
            solar_surplus.append(
                min(
                    max(0.0, solar_kwh[index] - house_w[index] * hours[index] / 1000),
                    max_power_w * hours[index] / 1000,
                )
            )

    replenish_to = (
        min_soc_pct
        if replenish_to_soc_pct is None
        else min(max(replenish_to_soc_pct, min_soc_pct), 100.0)
    )
    min_kwh = capacity_kwh * min_soc_pct / 100
    replenish_kwh = capacity_kwh * replenish_to / 100
    export_floor = (
        initial_value_eur_per_kwh + min_profit_eur_per_kwh
        if initial_value_eur_per_kwh is not None
        else None
    )

    def export_below_reserve_ok(index: int) -> bool:
        return export_floor is not None and prices[index] - taxes[index] + 1e-9 >= export_floor

    # Best full-tariff sale price in the remaining horizon (lookahead for the
    # per-kWh charge qualification).
    best_later = [0.0] * (count + 1)
    for index in range(count - 1, -1, -1):
        best_later[index] = max(best_later[index + 1], prices[index])

    # Best epex sale price in the remaining horizon (§10.36.13 export gate).
    best_later_epex = [0.0] * (count + 1)
    for index in range(count - 1, -1, -1):
        best_later_epex[index] = max(best_later_epex[index + 1], prices[index] - taxes[index])

    # Cheapest price in the remaining horizon (§10.36.4): only charge in a
    # quarter when no strictly cheaper quarter is still coming, so charging
    # shifts to the cheapest (usually later) dips and the reserve top-up lands at
    # the end of the horizon instead of early at a mediocre price.
    min_later = [math.inf] * (count + 1)
    for index in range(count - 1, -1, -1):
        min_later[index] = min(min_later[index + 1], prices[index])

    # Per-slot discharge cap (W): NOM demand cap below the reserve, max power
    # where export below the reserve is allowed.
    def discharge_cap(index: int) -> float:
        # §10.36.11: no house-demand cap on discharge (NOM is NOM).
        return max_power_w

    cap_w = [discharge_cap(index) for index in range(count)]

    # Sellable stored-side energy from slot `start` onward at a sale price that
    # still clears `buy_cost` + min profit (O(n^2), count <= 200).
    def sellable_from(start: int, buy_cost: float) -> float:
        total = 0.0
        for j in range(start, count):
            if prices[j] - buy_cost + 1e-12 >= min_profit_eur_per_kwh:
                total += cap_w[j] * hours[j] / 1000 * efficiency
        return total

    stored_kwh = capacity_kwh * initial_soc_pct / 100
    initial_stored_kwh = stored_kwh
    # Cost layers (kWh, EUR/kWh): discharging draws from the cheapest layer first
    # (LIFO on cost), so the per-kWh margin gate is evaluated against the cheapest
    # stored energy — the relevant "charge block" the user compares against —
    # instead of an average dragged up by expensive top-up charges (§10.36).
    layers = [[stored_kwh, initial_value_eur_per_kwh or 0.0]] if stored_kwh > 0 else []
    powers = [0.0] * count
    charge_sources = ["none"] * count
    discharge_modes = ["none"] * count
    soc = []
    profit_eur = 0.0
    for index in range(count):
        duration = hours[index]
        # Discharge cap: max power above the reserve or when export below the
        # reserve is allowed (§10.16); below the reserve only NOM demand.
        # §10.36.11: NOM discharge is NOT capped by the predicted house demand —
        # NOM is NOM; if the house uses more at some point that is fine (the
        # reserve exists for that and deviations average out). The per-kWh
        # margin gate with the blended NOM/export sale price self-regulates how
        # much is worth discharging.
        cap = max_power_w
        power = 0.0
        mode = "none"
        # §10.36.5: energy may go down to the hard min SOC via NOM below the
        # reserve (the reserve is a target, not a floor).
        if cap > 0 and stored_kwh > min_kwh + 1e-12:
            energy_power = (stored_kwh - min_kwh) * efficiency * 1000 / duration
            cheapest_cost = min((cost for kwh, cost in layers if kwh > 1e-12), default=0.0)
            house_kwh = house_w[index] * duration / 1000 if house_known[index] else 0.0
            # §10.36.12: two candidates per quarter (see below).
            # §10.36.9 anti-churn: never discharge right after a charge quarter
            # unless the sale price also clears that charge price + min profit
            # (prevents charge/discharge flapping around the reserve top-up).
            prev_buy_cost = (
                prices[index - 1] / efficiency if index > 0 and powers[index - 1] < 0 else None
            )
            # §10.36.10: cost basis is the dearest of the cheapest stored layer
            # and the last charge price — prevents charge/discharge flapping
            # around the reserve top-up at the end of a discharge phase.
            cost_basis = max(cheapest_cost, prev_buy_cost or 0.0)
            # The export candidate runs at full power; every kWh beyond the house
            # demand is exported at the epex price, so the marginal gate for the
            # export part is the pure epex price — discharging into export at a
            # loss is never planned (a blended average could still approve a small
            # loss-making export share). The NOM candidate covers the predicted
            # house demand and is gated on the full tariff, because in NOM mode
            # everything discharged offsets import at that price.
            full_power = min(cap, energy_power)
            nom_demand_w = (
                max(0.0, house_w[index] - solar_w[index]) if house_known[index] else 0.0
            )
            nom_power = (
                min(full_power, nom_demand_w)
                if nom_demand_w > nom_discharge_min_demand_w
                else 0.0
            )
            export_margin = (
                prices[index] - taxes[index] - cost_basis if full_power > 0 else -math.inf
            )
            nom_margin = prices[index] - cost_basis if nom_power > 0 else -math.inf
            # §10.36.13: with limited stored energy, discharge only near the best
            # remaining sale price — a mediocre quarter must not drain energy
            # that earns more at a later peak. §10.36.14: for NOM the band is
            # halved (no "start early, may cost a little" beyond half the min
            # profit) — NOM discharges only in the top band around the peak,
            # e.g. 17:00-20:00 at 0.33 when the horizon max is 0.358, but not
            # at 14:45 (0.306). Export keeps the full min-profit band on epex.
            near_peak_nom = prices[index] >= best_later[index] - min_profit_eur_per_kwh / 2
            near_peak_export = (
                prices[index] - taxes[index]
                >= best_later_epex[index] - min_profit_eur_per_kwh
            )
            if export_margin > min_profit_eur_per_kwh and near_peak_export:
                # Export also covers the house, so at full power it dominates NOM
                # whenever the epex price clears cost + min profit. When the
                # predicted demand already absorbs the full power there is no
                # export part at all — label it NOM.
                power = full_power
                export_share = max(0.0, 1.0 - house_kwh / (power * duration / 1000))
                mode = "export" if export_share > 1e-9 else "nom"
            elif nom_margin > min_profit_eur_per_kwh and near_peak_nom:
                # §10.36.11/§10.36.12: NOM is NOM — the slot plans the predicted
                # demand, but at execution the live house demand decides (not
                # capped by the forecast; see current_plan_dispatch).
                power = nom_power
                mode = "nom"
        if power > 0:
            sold_kwh = power * duration / 1000
            house_kwh = house_w[index] * duration / 1000 if house_known[index] else 0.0
            export_share = max(0.0, 1.0 - house_kwh / sold_kwh)
            sale = prices[index] - taxes[index] * export_share
            drawn = sold_kwh / efficiency
            # Draw from the cheapest layers first (the gate above uses the layer
            # costs). §10.36.15: profit does NOT subtract the drawn layer cost
            # here — charged energy was already expensed at purchase, and the
            # beginning inventory is debited once at the end; subtracting the
            # drawn cost too would double-count it.
            remaining = drawn
            for layer in sorted(layers, key=lambda item: item[1]):
                if remaining <= 1e-12:
                    break
                take = min(layer[0], remaining)
                layer[0] -= take
                remaining -= take
            layers[:] = [layer for layer in layers if layer[0] > 1e-12]
            profit_eur += sale * sold_kwh
            stored_kwh -= drawn
            powers[index] = power
            discharge_modes[index] = mode
        else:
            # Charge: safety top-up pending, or this dip qualifies per kWh.
            # Never charge more than the energy that can still be discharged
            # later at a sale price clearing this buy price + min profit (plus
            # the safety top-up), so mediocre dips cannot fill the battery and
            # dilute the average cost.
            buy_cost = prices[index] / efficiency
            useful = replenish_kwh + sellable_from(index + 1, buy_cost)
            headroom_power = (capacity_kwh - stored_kwh) * 1000 / (efficiency * duration)
            useful_power = max(0.0, useful - stored_kwh) * 1000 / (efficiency * duration)
            dearest_cost = max((cost for kwh, cost in layers if kwh > 1e-12), default=0.0)
            # Safety top-up (§10.35/§10.36.6): below min SOC always charge (hard
            # floor); the reserve (30 %) is the target reached at the transition
            # from discharge to charge — i.e. when the previous slot discharged
            # — not as a top-up at the end of the horizon.
            hard_topup = (
                replenish_to_soc_pct is not None and stored_kwh < min_kwh - 1e-12
            )
            # §10.36.8/§10.36.14: the reserve target is also applied at the end of
            # the horizon, but only at a strict running price minimum — the
            # "may cost a little more" tolerance does NOT apply to the 30 % top-up.
            soft_topup = (
                replenish_to_soc_pct is not None
                and stored_kwh < replenish_kwh - 1e-12
                and prices[index] <= min_later[index + 1] + 1e-12
            )
            topup_pending = hard_topup or soft_topup
            qualifies = (
                prices[index] <= min_later[index + 1] + 1e-12
                and best_later[index + 1] - buy_cost + 1e-12 >= min_profit_eur_per_kwh
            )
            # Buying cheaper than the average stored cost also justifies a
            # charge (it lowers the blend), otherwise cap by sellable energy.
            limit_power = (
                headroom_power if dearest_cost - buy_cost > 1e-9 else useful_power
            )
            if min(headroom_power, limit_power) > 1e-9 and (topup_pending or qualifies):
                power = min(max_power_w, headroom_power, limit_power)
                solar_power = solar_surplus[index] * 1000 / duration
                solar_part = min(power, solar_power)
                grid_part = power - solar_part
                purchase_eur = (
                    grid_part * duration / 1000 * prices[index]
                    + solar_part * duration / 1000 * (prices[index] - taxes[index])
                )
                added_kwh = power * efficiency * duration / 1000
                stored_kwh += added_kwh
                layers.append([added_kwh, purchase_eur / added_kwh])
                powers[index] = -power
                charge_sources[index] = "solar" if grid_part <= 1e-9 else "grid"
                profit_eur -= purchase_eur
        soc.append(stored_kwh / capacity_kwh * 100)
    # §10.36.15 accrual accounting: charge costs are expensed when bought, so credit
    # the energy still stored at the end of the horizon at its layer cost and
    # subtract the beginning inventory value — otherwise a plan that ends at the
    # 30 % reserve looks deeply negative while the energy is simply still stored.
    profit_eur += sum(kwh * cost for kwh, cost in layers)
    if initial_value_eur_per_kwh is not None:
        profit_eur -= initial_stored_kwh * initial_value_eur_per_kwh
    return QuarterPlan(
        tuple(powers),
        tuple(soc),
        profit_eur,
        tuple(charge_sources),
        "marginal",
        export_floor,
        tuple(discharge_modes),
    )

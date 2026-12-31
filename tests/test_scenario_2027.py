"""Regression scenario §10.33: 2027 tariffs (export valued at the EPEX price).

User scenario (2026-12-12): no solar, fixed 9 cent energy tax + 21 % BTW, hourly net
prices 0-5h 0.15 / 6-9h 0.30 / 10-14h 0.16 / 15-17h 0.20 / 18-21h 0.90 / 22-23h 0.22
EUR/kWh, repeated; house demand 1 kW from 06:00-23:00 (2 kW from 18:00-20:00) and
300 W at night. The planner receives the effective deduction so that
price - deduction = epex = price / 1.21 - 0.09 (2027 mode, export reserve 30 %).
"""

import pytest

from custom_components.nexus_controller.quarter_planner import (
    plan_quarters,
    plan_quarters_marginal,
)
from custom_components.nexus_controller.utils import epex_price

TAX = 0.09
VAT = 1.21


def _hourly_net_prices() -> dict[int, float]:
    prices = {h: 0.15 for h in range(0, 6)}
    prices.update({h: 0.30 for h in range(6, 10)})
    prices.update({h: 0.16 for h in range(10, 15)})
    prices.update({h: 0.20 for h in range(15, 18)})
    prices.update({h: 0.90 for h in range(18, 22)})
    prices.update({h: 0.22 for h in range(22, 24)})
    return prices


def _house_w(quarter: int) -> float:
    hour = (quarter // 4) % 24
    if 18 <= hour < 20:
        return 2000.0
    if 6 <= hour < 23:
        return 1000.0
    return 300.0


def _run(days: int):
    hourly = _hourly_net_prices()
    quarters = days * 96
    prices = [hourly[(q // 4) % 24] for q in range(quarters)]
    taxes = [price - epex_price(price, TAX) for price in prices]
    house = [_house_w(q) for q in range(quarters)]
    result = plan_quarters(
        prices,
        capacity_kwh=20.48,
        initial_soc_pct=30.0,
        min_soc_pct=10.0,
        max_power_w=10000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.06,
        export_tax_eur_per_kwh=taxes[0],
        initial_value_eur_per_kwh=0.10,
        export_taxes_eur_per_kwh=taxes,
        solar_kwh=None,
        durations_hours=[0.25] * quarters,
        export_reserve_soc_pct=30.0,
        house_forecast_w=house,
        nom_charge_min_surplus_w=200.0,
        nom_discharge_min_demand_w=200.0,
    )
    return result, prices


def test_2027_scenario_two_days_arbitrage_shape():
    """Two-day run: charge only in the cheap blocks at max power, discharge only at the
    0.30/0.90 blocks, SOC stays within bounds, and the plan is clearly profitable."""
    result, prices = _run(days=2)

    assert result.profit_eur > 15.0
    assert min(result.soc_pct) >= 10.0 - 1e-6
    assert max(result.soc_pct) <= 100.0 + 1e-6
    # Charging happens only where the net price is in the cheap 0.15/0.16 blocks.
    for power, price in zip(result.power_w, prices, strict=True):
        if power < 0:
            assert price <= 0.16 + 1e-9
        if power > 0:
            assert price >= 0.30 - 1e-9
    # Front-loaded max-power charging (§10.26/§10.28) and a near-full-power discharge peak.
    assert min(result.power_w) == pytest.approx(-10000.0)
    assert max(result.power_w) > 9000.0
    # Day 1 evening peak (18:00-20:00) discharges on average.
    assert sum(result.power_w[72:76]) / 4 > 0
    assert sum(result.power_w[76:80]) / 4 > 0


def test_2027_scenario_single_day_discharges_below_the_export_reserve_at_the_peak():
    """One-day horizon: the 0.90 EUR/kWh peak (epex 0.654) clears stored value + min
    earnings, so §10.16 allows export below the 30 % reserve down to the minimum SOC."""
    result, prices = _run(days=1)

    assert min(result.soc_pct) <= 10.0 + 1e-6  # reaches the 10 % minimum
    # 18:00-19:30 runs at full power (2 kW NOM + 8 kW export), 19:45 only NOM.
    for q in range(72, 79):
        assert result.power_w[q] == pytest.approx(10000.0)
    assert result.power_w[79] == pytest.approx(2000.0)
    # Nothing is planned during the expensive block after the battery is empty.
    assert all(power == 0.0 for power in result.power_w[80:88])


def _run_low_soc(prices, house, replenish_to_soc_pct, initial_soc_pct=11.0):
    taxes = [price - epex_price(price, TAX) for price in prices]
    return plan_quarters(
        prices,
        capacity_kwh=20.48,
        initial_soc_pct=initial_soc_pct,
        min_soc_pct=10.0,
        max_power_w=10000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.06,
        export_tax_eur_per_kwh=taxes[0],
        initial_value_eur_per_kwh=0.10,
        export_taxes_eur_per_kwh=taxes,
        solar_kwh=None,
        durations_hours=[0.25] * len(prices),
        export_reserve_soc_pct=30.0,
        replenish_to_soc_pct=replenish_to_soc_pct,
        house_forecast_w=house,
        nom_charge_min_surplus_w=200.0,
        nom_discharge_min_demand_w=200.0,
    )


def test_2027_low_soc_tops_up_to_export_reserve_on_profitable_peak():
    """§10.35: starting at 11 % SOC in 2027 reserve mode, the deficit is counted against
    the 30 % export reserve (not just the 10 % minimum), so the planner charges enough
    to cover the safety margin plus the round trip before the 0.90 peak."""
    prices = [0.15, 0.15, 0.15, 0.15, 0.90, 0.90, 0.90, 0.90]
    house = [1000.0] * 8
    result = _run_low_soc(prices, house, replenish_to_soc_pct=30.0)

    assert any(power < 0 for power in result.power_w[:4])  # charges in the cheap block
    assert max(result.soc_pct) > 30.0  # topped up beyond the reserve for the round trip
    assert any(power > 0 for power in result.power_w[4:])  # discharges at the peak
    assert result.profit_eur > 0.0


def test_2027_reserve_deficit_blocks_selling_stored_value_below_reserve():
    """§10.35: while the reserve top-up is pending (deficit > 0), stored value is not
    sold off below the reserve; with replenish_to_soc_pct=None (legacy behaviour, deficit
    only to min SOC) the same scenario does sell the initial value."""
    prices = [0.30, 0.30, 0.30, 0.30, 0.36, 0.36, 0.36, 0.36]
    house = [1000.0] * 8
    reserve = _run_low_soc(prices, house, replenish_to_soc_pct=30.0)
    legacy = _run_low_soc(prices, house, replenish_to_soc_pct=None)

    assert all(power == 0.0 for power in reserve.power_w)
    assert any(power > 0 for power in legacy.power_w)


def test_replenish_to_soc_pct_validation():
    """§10.35: replenish_to_soc_pct must lie within [min_soc_pct, 100]."""
    prices = [0.30] * 4
    house = [300.0] * 4
    for invalid in (5.0, 101.0):
        with pytest.raises(ValueError):
            _run_low_soc(prices, house, replenish_to_soc_pct=invalid)


def test_2027_marginal_planner_charges_both_dips_and_nom_discharges_whole_plateau():
    """§10.36 regression: per-quarter marginal planning on a 2027-01-01-like day —
    a cheap dip (0.18 incl), a high-price plateau (0.27 incl, 15:30-18:00-like window)
    with varying house demand 1200-3600 W, and a second cheaper dip (0.12 incl).

    The marginal planner charges in *both* dips (non-contiguous charge blocks,
    each profitable per kWh: 0.27 - 0.18/0.97 = 0.084 >= 0.06 and
    0.22 - 0.12/0.97 = 0.096 >= 0.06, plus the 30 % reserve top-up), and it
    discharges NOM at the house-demand cap in *every* plateau quarter instead of
    only the single best block. SOC stays within [min SOC, 100 %] and no export
    below the 30 % reserve happens (every discharge is capped by the house)."""
    prices = [0.18, 0.18] + [0.27] * 6 + [0.12] * 4 + [0.22] * 2
    house = (
        [0.0, 0.0]
        + [1200.0, 1800.0, 2400.0, 3600.0, 3000.0, 2400.0]
        + [0.0] * 6
    )
    taxes = [price - epex_price(price, TAX) for price in prices]
    result = plan_quarters_marginal(
        prices,
        capacity_kwh=20.48,
        initial_soc_pct=11.0,
        min_soc_pct=10.0,
        max_power_w=10000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.06,
        export_tax_eur_per_kwh=taxes[0],
        initial_value_eur_per_kwh=0.10,
        export_taxes_eur_per_kwh=taxes,
        solar_kwh=None,
        durations_hours=[0.25] * len(prices),
        export_reserve_soc_pct=30.0,
        replenish_to_soc_pct=30.0,
        house_forecast_w=house,
        nom_charge_min_surplus_w=200.0,
        nom_discharge_min_demand_w=200.0,
    )

    assert result.strategy == "marginal"
    dip1, plateau, dip2 = result.power_w[:2], result.power_w[2:8], result.power_w[8:12]
    # (a) Charging happens in both dips — two non-contiguous charge blocks.
    assert all(power < 0 for power in dip1)
    assert all(power < 0 for power in dip2)
    # (b) NOM discharge per quarter at the house-demand cap across the whole
    # high-price window (not just the single best block).
    assert all(power > 0 for power in plateau)
    for power, demand in zip(plateau, house[2:8], strict=True):
        assert power == pytest.approx(demand)
    # (c) SOC stays above the minimum and within capacity, and nothing is exported
    # below the reserve: every discharge is NOM-capped by the house demand.
    assert min(result.soc_pct) >= 10.0 - 1e-6
    assert max(result.soc_pct) <= 100.0 + 1e-6
    for power, demand in zip(result.power_w, house, strict=True):
        if power > 0:
            assert power <= demand + 1e-6


def test_2027_marginal_discharge_gate_uses_cheapest_layer_not_average():
    """§10.36: an expensive safety top-up charge must not block NOM discharge across
    the high-price plateau. The per-kWh margin gate is evaluated against the
    cheapest stored cost layer (the relevant charge block), not the blended average."""
    from custom_components.nexus_controller.quarter_planner import plan_quarters_marginal

    # 8 quarters: expensive top-up hour, cheap night dip, high plateau with demand.
    prices = [0.30, 0.30, 0.12, 0.12, 0.27, 0.27, 0.27, 0.27]
    taxes = [price - epex_price(price, TAX) for price in prices]
    house = [300.0, 300.0, 300.0, 300.0, 3000.0, 2500.0, 2000.0, 1500.0]
    result = plan_quarters_marginal(
        prices,
        capacity_kwh=20.48,
        initial_soc_pct=11.0,
        min_soc_pct=10.0,
        max_power_w=10000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.06,
        export_tax_eur_per_kwh=taxes[0],
        initial_value_eur_per_kwh=0.10,
        export_taxes_eur_per_kwh=taxes,
        solar_kwh=None,
        durations_hours=[0.25] * 8,
        export_reserve_soc_pct=30.0,
        replenish_to_soc_pct=30.0,
        house_forecast_w=house,
        nom_charge_min_surplus_w=200.0,
        nom_discharge_min_demand_w=200.0,
    )
    # Charges in the top-up and the cheap dip, then NOM discharge in every plateau
    # quarter at the demand cap (cheapest stored layer ~0.12/0.97 clears 0.27 - 0.06).
    assert result.power_w[2] < 0 and result.power_w[3] < 0  # cheap-dip charge (incl. top-up)
    for q in range(4, 8):
        assert result.power_w[q] == pytest.approx(house[q], abs=1.0)
    assert min(result.soc_pct) >= 10.0 - 1e-6


def test_2027_marginal_topup_waits_for_below_average_price():
    """§10.36.2: the safety top-up to the 30% reserve must not charge in an expensive
    hour while cheaper quarters are still coming; it waits for a quarter at or below
    the remaining average price. Below min SOC it still charges at any price."""
    from custom_components.nexus_controller.quarter_planner import plan_quarters_marginal

    # Expensive evening first, cheap night dip later, high plateau after.
    prices = [0.30, 0.30, 0.12, 0.12, 0.27, 0.27, 0.27, 0.27]
    taxes = [price - epex_price(price, TAX) for price in prices]
    house = [300.0] * 8
    result = plan_quarters_marginal(
        prices,
        capacity_kwh=20.48,
        initial_soc_pct=11.0,
        min_soc_pct=10.0,
        max_power_w=10000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.06,
        export_tax_eur_per_kwh=taxes[0],
        initial_value_eur_per_kwh=0.10,
        export_taxes_eur_per_kwh=taxes,
        solar_kwh=None,
        durations_hours=[0.25] * 8,
        export_reserve_soc_pct=30.0,
        replenish_to_soc_pct=30.0,
        house_forecast_w=house,
        nom_charge_min_surplus_w=200.0,
        nom_discharge_min_demand_w=200.0,
    )
    # No grid charging at the expensive 0.30 quarters (top-up waits for the 0.12 dip).
    assert result.power_w[0] >= 0 or result.charge_source[0] != "grid"
    assert result.power_w[1] >= 0 or result.charge_source[1] != "grid"
    assert result.power_w[2] < 0  # top-up happens in the cheap dip
    assert result.soc_pct[3] >= 30.0 - 1e-6 or result.soc_pct[2] >= 30.0 - 1e-6

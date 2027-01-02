"""Offline scenarios for a chronological quarter-hour battery planner."""

import asyncio
import random
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import custom_components.nexus_controller as integration_module
from custom_components.nexus_controller import actuator as actuator_module
from custom_components.nexus_controller import coordinator as coordinator_module
from custom_components.nexus_controller.charging import inverter_efficiency
from custom_components.nexus_controller.const import (
    CONF_BATTERY_POWER,
    CONF_BATTERY_SOC,
    CONF_ELECTRICITY_PRICE,
    CONF_GRID_POWER_L1,
    CONF_GRID_POWER_L2,
    CONF_GRID_POWER_L3,
    CONF_SOLAR_HOURLY_TODAY,
    CONF_SOLAR_HOURLY_TOMORROW,
    SET_CONTROL_ENABLED,
    SET_DIRECTION_DELAY,
    SET_DISCHARGE_OFFSET,
    SET_EXPORT_INCLUDES_TAX,
    SET_MIN_CONTROL_POWER,
    SET_MIN_DISCHARGE_SOC,
    SET_MIN_EARNINGS,
    SET_NOM_CHARGE_MIN_SURPLUS_W,
    SET_NOM_DISCHARGE_MIN_DEMAND_W,
    SET_PLAN_FREEZE_QUARTERS,
    SET_PLAN_INTERVAL_S,
    SET_RESERVED_ROOM,
    SET_TAX,
    SETTING_DEFAULTS,
)
from custom_components.nexus_controller.coordinator import NexusCoordinator, export_deduction
from custom_components.nexus_controller.dispatch import DispatchPlan
from custom_components.nexus_controller.number import SETTINGS, NexusSettingNumber
from custom_components.nexus_controller.quarter_planner import (
    current_plan_dispatch,
    forecast_quarters,
    forecast_quarters_with_current,
    plan_quarters,
    plan_quarters_marginal,
    slot_action,
)
from tests.test_actuator import _actuator, _calls


def test_planned_dispatch_fails_idle_for_expired_or_missing_measurements():
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    slot = {
        "start": now.isoformat(),
        "duration_hours": 0.25,
        "power_w": 5000.0,
        "charge_source": "none",
        "discharge_mode": "export",
    }
    inputs = {
        "now": now,
        "soc_pct": 80.0,
        "min_soc_pct": 10.0,
        "export_reserve_soc_pct": 30.0,
        "max_charge_w": 4000.0,
        "max_discharge_w": 3000.0,
        "grid_import_w": 500.0,
        "battery_power_w": 0.0,
        "measurement_ages_s": (0, 0, 0, 0, 0),
        "max_measurement_age_s": 120.0,
    }

    assert current_plan_dispatch(slot, **inputs).power_w == 3000.0
    assert (
        current_plan_dispatch(slot, **{**inputs, "now": now + timedelta(minutes=16)}).mode == "idle"
    )
    assert current_plan_dispatch(slot, **{**inputs, "grid_import_w": None}).mode == "idle"
    assert current_plan_dispatch(slot, **{**inputs, "soc_pct": 30.0}).mode == "idle"


def test_solar_plan_requires_actual_solar_surplus():
    now = datetime(2026, 11, 9, 12, tzinfo=UTC)
    slot = {
        "start": now.isoformat(),
        "duration_hours": 0.25,
        "power_w": -1000.0,
        "charge_source": "solar",
    }
    inputs = {
        "now": now,
        "soc_pct": 50.0,
        "min_soc_pct": 10.0,
        "export_reserve_soc_pct": 30.0,
        "max_charge_w": 5000.0,
        "max_discharge_w": 5000.0,
        "grid_import_w": 500.0,
        "battery_power_w": 0.0,
        "pv_power_w": 1000.0,
        "measurement_ages_s": (0, 0, 0, 0, 0),
        "max_measurement_age_s": 30.0,
    }

    assert current_plan_dispatch(slot, **inputs).mode == "idle"
    result = current_plan_dispatch(slot, **{**inputs, "grid_import_w": -500.0})
    assert (result.mode, result.reason) == ("charge", "pv_surplus_reduce_export")
    assert result.power_w == 500.0
    assert (
        current_plan_dispatch(slot, **{**inputs, "grid_import_w": -500.0, "pv_power_w": None}).mode
        == "idle"
    )
    capped = current_plan_dispatch(slot, **{**inputs, "grid_import_w": -500.0, "pv_power_w": 200.0})
    assert capped.power_w == 200.0


def test_unknown_discharge_mode_is_not_assumed_to_be_export():
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    slot = {"start": now.isoformat(), "duration_hours": 0.25, "power_w": 5000.0}

    result = current_plan_dispatch(
        slot,
        now=now,
        soc_pct=80.0,
        min_soc_pct=10.0,
        export_reserve_soc_pct=30.0,
        max_charge_w=10_000.0,
        max_discharge_w=10_000.0,
        grid_import_w=500.0,
        battery_power_w=0.0,
        measurement_ages_s=(0, 0, 0, 0, 0),
        max_measurement_age_s=30.0,
    )

    assert result.mode == "idle"


def test_planned_export_cannot_exceed_inverter_rating():
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    slot = {
        "start": now.isoformat(),
        "duration_hours": 0.25,
        "power_w": 20_000.0,
        "discharge_mode": "export",
    }

    result = current_plan_dispatch(
        slot,
        now=now,
        soc_pct=80.0,
        min_soc_pct=10.0,
        export_reserve_soc_pct=30.0,
        max_charge_w=20_000.0,
        max_discharge_w=20_000.0,
        grid_import_w=500.0,
        battery_power_w=0.0,
        measurement_ages_s=(0, 0, 0, 0, 0),
        max_measurement_age_s=30.0,
    )

    assert result.power_w == 10_000.0


def test_planned_reversal_uses_actuator_idle_delay(monkeypatch):
    actuator, hass = _actuator()
    clock = [1000.0]
    monkeypatch.setattr(actuator_module.time, "monotonic", lambda: clock[0])
    start = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    common = {
        "min_soc_pct": 10.0,
        "export_reserve_soc_pct": 30.0,
        "max_charge_w": 10_000.0,
        "max_discharge_w": 10_000.0,
        "grid_import_w": 0.0,
        "battery_power_w": 0.0,
        "measurement_ages_s": (0, 0, 0, 0, 0),
        "max_measurement_age_s": 30.0,
    }
    charge = {
        "start": start.isoformat(),
        "duration_hours": 0.25,
        "power_w": -5000.0,
        "charge_source": "grid",
    }
    charge_action = current_plan_dispatch(charge, now=start, soc_pct=50.0, **common)
    assert (
        asyncio.run(
            actuator.async_apply(
                charge_action.mode, charge_action.power_w, min_interval_s=10, direction_delay_s=60
            )
        )
        == "mode_started"
    )

    next_start = start + timedelta(minutes=15)
    clock[0] += 900
    sell = {
        "start": next_start.isoformat(),
        "duration_hours": 0.25,
        "power_w": 5000.0,
        "discharge_mode": "export",
    }
    sell_action = current_plan_dispatch(sell, now=next_start, soc_pct=70.0, **common)
    assert (
        asyncio.run(
            actuator.async_apply(
                sell_action.mode, sell_action.power_w, min_interval_s=10, direction_delay_s=60
            )
        )
        == "idle_before_reverse"
    )
    assert _calls(hass)[-2:] == [
        ("number", "set_value", {"entity_id": "number.cp", "value": 0}),
        ("solis_modbus", "solis_stop_force_charge_discharge", {}),
    ]
    clock[0] += 74
    assert (
        asyncio.run(
            actuator.async_apply(
                sell_action.mode, sell_action.power_w, min_interval_s=10, direction_delay_s=60
            )
        )
        == "waiting_direction_delay"
    )
    clock[0] += 1
    assert (
        asyncio.run(
            actuator.async_apply(
                sell_action.mode, sell_action.power_w, min_interval_s=10, direction_delay_s=60
            )
        )
        == "mode_started"
    )


def test_stale_or_missing_measurement_reports_fail_idle():
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    slot = {
        "start": now.isoformat(),
        "duration_hours": 0.25,
        "power_w": 5000.0,
        "discharge_mode": "export",
    }
    inputs = {
        "now": now,
        "soc_pct": 80.0,
        "min_soc_pct": 10.0,
        "export_reserve_soc_pct": 30.0,
        "max_charge_w": 10_000.0,
        "max_discharge_w": 10_000.0,
        "grid_import_w": 500.0,
        "battery_power_w": 0.0,
        "measurement_ages_s": (1.0, 2.0, 3.0, 4.0, 5.0),
        "max_measurement_age_s": 120.0,
    }

    assert current_plan_dispatch(slot, **inputs).mode == "discharge"
    assert current_plan_dispatch(slot, **{**inputs, "measurement_ages_s": None}).mode == "idle"
    assert current_plan_dispatch(
        slot, **{**inputs, "measurement_ages_s": (130, 130, 36.42, 4, 5)}
    ).mode == "discharge"
    assert (
        current_plan_dispatch(slot, **{**inputs, "measurement_ages_s": (121, 122, 123, 4, 5)}).mode
        == "idle"
    )
    assert (
        current_plan_dispatch(slot, **{**inputs, "measurement_ages_s": (1, 2, 3, 121, 5)}).mode
        == "idle"
    )
    assert (
        current_plan_dispatch(slot, **{**inputs, "measurement_ages_s": (1, 2, 3, 4)}).mode == "idle"
    )


@pytest.mark.parametrize(
    "override",
    [
        {"slot": None},
        {"slot": {"start": "not-a-date", "duration_hours": 0.25, "power_w": -1000}},
        {"slot": {"start": "2026-11-09T12:15:00+00:00", "duration_hours": 0.25, "power_w": -1000}},
        {"slot": {"start": "2026-11-09T12:00:00+00:00", "duration_hours": 0, "power_w": -1000}},
        {"battery_power_w": None},
        {"max_charge_w": None},
        {"max_discharge_w": float("nan")},
        {"soc_pct": 100.0},
        {"soc_pct": -1.0},
    ],
)
def test_planned_grid_charging_fails_idle_for_invalid_inputs(override):
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    arguments = {
        "slot": {
            "start": now.isoformat(),
            "duration_hours": 0.25,
            "power_w": -10_000.0,
            "charge_source": "grid",
        },
        "now": now,
        "soc_pct": 50.0,
        "min_soc_pct": 10.0,
        "export_reserve_soc_pct": 30.0,
        "max_charge_w": 4000.0,
        "max_discharge_w": 3000.0,
        "grid_import_w": 500.0,
        "battery_power_w": 0.0,
        "measurement_ages_s": (0, 0, 0, 0, 0),
        "max_measurement_age_s": 30.0,
    }
    arguments.update(override)

    assert current_plan_dispatch(**arguments).mode == "idle"


def test_planned_grid_charging_respects_live_phase_cap():
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    slot = {
        "start": now.isoformat(),
        "duration_hours": 0.25,
        "power_w": -10_000.0,
        "charge_source": "grid",
    }

    result = current_plan_dispatch(
        slot,
        now=now,
        soc_pct=50.0,
        min_soc_pct=10.0,
        export_reserve_soc_pct=30.0,
        max_charge_w=4000.0,
        max_discharge_w=3000.0,
        grid_import_w=500.0,
        battery_power_w=0.0,
        measurement_ages_s=(0, 0, 0, 0, 0),
        max_measurement_age_s=30.0,
    )

    assert (result.mode, result.power_w) == ("charge", 4000.0)


def test_nom_discharge_uses_minimum_soc_instead_of_export_reserve():
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    slot = {
        "start": now.isoformat(),
        "duration_hours": 0.25,
        "power_w": 1000.0,
        "charge_source": "none",
        "discharge_mode": "nom",
    }
    inputs = {
        "now": now,
        "soc_pct": 20.0,
        "min_soc_pct": 10.0,
        "export_reserve_soc_pct": 30.0,
        "max_charge_w": 4000.0,
        "max_discharge_w": 3000.0,
        "grid_import_w": 500.0,
        "battery_power_w": 0.0,
        "measurement_ages_s": (0, 0, 0, 0, 0),
        "max_measurement_age_s": 30.0,
    }

    result = current_plan_dispatch(slot, **inputs)

    assert (result.mode, result.power_w, result.reason) == (
        "discharge",
        500.0,
        "high_price_no_solar_reduce_import",
    )
    assert current_plan_dispatch(slot, **{**inputs, "soc_pct": 10.0}).mode == "idle"
    assert current_plan_dispatch(slot, **{**inputs, "grid_import_w": -1.0}).mode == "idle"


def test_two_profitable_cycles_beat_one_later_peak():
    prices = [0.30] * 8 + [0.60] * 8 + [0.40] * 8 + [0.80] * 8
    result = plan_quarters(
        prices,
        capacity_kwh=20.0,
        initial_soc_pct=0.0,
        min_soc_pct=0.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
    )

    assert result.profit_eur == pytest.approx(14.0)
    assert result.soc_pct[-1] == pytest.approx(0.0)
    assert sum(power > 0 for power in result.power_w) == 16
    assert sum(power < 0 for power in result.power_w) == 16


def test_power_dependent_efficiency_drives_planned_soc():
    result = plan_quarters(
        [0.10, 0.90],
        capacity_kwh=2.5,
        initial_soc_pct=0.0,
        min_soc_pct=0.0,
        max_power_w=500.0,
        efficiency=0.96,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
        use_power_efficiency=True,
    )

    charged_kwh = -result.power_w[0] / 4000 * inverter_efficiency(result.power_w[0])
    assert result.power_w[0] == pytest.approx(-500.0, abs=0.01)
    assert result.soc_pct[0] == pytest.approx(charged_kwh / 2.5 * 100)
    # §10.23: the discharge block ends at min SOC (0), so its terminal slot runs at
    # max power and the SOC series clamps at the goal; profit is computed pre-boost.
    assert result.power_w[1] == pytest.approx(500.0)
    assert result.soc_pct[-1] == pytest.approx(0.0, abs=1e-6)
    pre_boost_discharge_w = charged_kwh * 4000 * inverter_efficiency(500.0)
    actual_profit = pre_boost_discharge_w / 4000 * 0.90 - (-result.power_w[0] / 4000) * 0.10
    assert result.profit_eur == pytest.approx(actual_profit)


def test_legacy_efficiency_mode_uses_the_same_fixed_average():
    arguments = {
        "capacity_kwh": 2.5,
        "initial_soc_pct": 0.0,
        "min_soc_pct": 0.0,
        "max_power_w": 500.0,
        "efficiency": 0.97,
        "min_profit_eur_per_kwh": 0.15,
        "export_tax_eur_per_kwh": 0.0,
    }
    fixed = plan_quarters([0.25, 0.45], **arguments)
    curve = plan_quarters([0.25, 0.45], use_power_efficiency=True, **arguments)

    assert fixed.profit_eur > 0
    assert curve.profit_eur == pytest.approx(fixed.profit_eur)
    assert curve.power_w == pytest.approx(fixed.power_w)


def test_power_curve_values_solar_energy_at_its_own_efficiency():
    plan = plan_quarters(
        [0.50, 0.90],
        capacity_kwh=2.5,
        initial_soc_pct=0.0,
        min_soc_pct=0.0,
        max_power_w=10_000.0,
        efficiency=0.96,
        min_profit_eur_per_kwh=0.28,
        export_tax_eur_per_kwh=0.11,
        solar_kwh=[0.25, 0.0],
        use_power_efficiency=True,
    )

    assert plan.charge_source[0] == "solar"
    charged_kwh = -plan.power_w[0] / 4000 * inverter_efficiency(plan.power_w[0], pv_share=1)
    assert plan.soc_pct[0] == pytest.approx(charged_kwh / 2.5 * 100)
    # §10.23: solar charge blocks are not boosted, but the discharge block ending at
    # min SOC runs its terminal slot at max power; the SOC clamps at the goal.
    assert plan.power_w[1] == pytest.approx(10_000.0)
    assert plan.soc_pct[-1] == pytest.approx(0.0, abs=1e-6)
    pre_boost_discharge_w = charged_kwh * 4000 * inverter_efficiency(10_000.0)
    actual_profit = pre_boost_discharge_w / 4000 * (0.90 - 0.11) - (-plan.power_w[0] / 4000) * (
        0.50 - 0.11
    )
    assert plan.profit_eur == pytest.approx(actual_profit)


@pytest.mark.parametrize("use_power_efficiency", [False, True])
def test_randomized_plans_obey_energy_soc_and_power_limits(use_power_efficiency):
    randomizer = random.Random(1907)
    for _ in range(100):
        prices = [randomizer.uniform(-0.1, 0.9) for _ in range(12)]
        solar = [randomizer.uniform(0, 1) for _ in prices]
        initial = randomizer.uniform(10, 100)
        efficiency = randomizer.uniform(0.85, 1.0)
        durations = [randomizer.uniform(0.02, 0.25), *([0.25] * 11)]
        result = plan_quarters(
            prices,
            capacity_kwh=20.8,
            initial_soc_pct=initial,
            min_soc_pct=10.0,
            max_power_w=10_000.0,
            efficiency=efficiency,
            min_profit_eur_per_kwh=0.15,
            export_tax_eur_per_kwh=0.11,
            initial_value_eur_per_kwh=0.25,
            house_load_w=500.0,
            solar_kwh=solar,
            durations_hours=durations,
            use_power_efficiency=use_power_efficiency,
        )

        stored = 20.8 * initial / 100
        for power, soc, duration, source, pv in zip(
            result.power_w, result.soc_pct, durations, result.charge_source, solar, strict=True
        ):
            assert abs(power) <= 10_000 + 1e-7
            assert 10 - 1e-7 <= soc <= 100 + 1e-7
            effective = efficiency
            if use_power_efficiency and power < 0:
                charge_energy = -power * duration / 1000
                solar_share = min(1.0, max(0, pv - 500 * duration / 1000) / charge_energy)
                effective = inverter_efficiency(power, pv_share=solar_share)
            elif use_power_efficiency and power > 0:
                effective = inverter_efficiency(power)
            stored += (-power * effective if power < 0 else -power / effective) * duration / 1000
            # §10.23: a boosted terminal slot commands max power, so the running stored
            # energy is clamped at the goal (100 % / min SOC) exactly like the planner.
            if power < 0:
                stored = min(stored, 20.8)
            elif power > 0:
                stored = max(stored, 20.8 * 10.0 / 100)
            assert soc == pytest.approx(stored / 20.8 * 100)
            if source == "solar":
                assert -power * duration / 1000 <= max(0, pv - 500 * duration / 1000) + 1e-7


def test_each_cycle_must_meet_its_own_margin():
    result = plan_quarters(
        [0.40, 0.60, 0.55, 0.65],
        capacity_kwh=2.5,
        initial_soc_pct=0.0,
        min_soc_pct=0.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
    )

    assert result.power_w == pytest.approx((-10_000, 0, 0, 10_000))
    assert result.profit_eur == pytest.approx(0.625)


def test_tax_losses_and_reserve_bound_the_plan():
    result = plan_quarters(
        [0.20, 0.60],
        capacity_kwh=10.0,
        initial_soc_pct=80.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=0.9,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.11,
    )

    assert all(10 <= value <= 100 for value in result.soc_pct)
    assert result.soc_pct[-1] == pytest.approx(80.0)
    # §10.23: the charge block ends at 100 %, so its terminal slot runs at max power.
    assert result.power_w[0] == pytest.approx(-10_000.0)
    assert result.power_w[1] == pytest.approx(2 * 0.9 * 4000)
    assert result.profit_eur == pytest.approx(1.8 * (0.60 - 0.11 - 0.20 / 0.9**2))


def test_cannot_discharge_at_a_peak_before_charging():
    result = plan_quarters(
        [0.90, 0.10],
        capacity_kwh=5.0,
        initial_soc_pct=50.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=0.95,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
    )

    assert result.power_w == (0.0, 0.0)
    assert result.profit_eur == 0.0


def test_existing_full_battery_can_discharge_at_a_profitable_peak():
    result = plan_quarters(
        [0.20, 0.80, 0.20, 0.70],
        capacity_kwh=2.5,
        initial_soc_pct=100.0,
        min_soc_pct=0.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
        initial_value_eur_per_kwh=0.30,
    )

    assert result.power_w == pytest.approx((0, 10_000, -10_000, 10_000))
    assert result.soc_pct == pytest.approx((100, 0, 100, 0))
    assert result.profit_eur == pytest.approx(2.5)


def test_existing_inventory_respects_minimum_soc_and_profit():
    settings = {
        "capacity_kwh": 10.0,
        "initial_soc_pct": 50.0,
        "min_soc_pct": 10.0,
        "max_power_w": 10_000.0,
        "efficiency": 1.0,
        "min_profit_eur_per_kwh": 0.15,
        "export_tax_eur_per_kwh": 0.0,
        "initial_value_eur_per_kwh": 0.30,
    }

    insufficient = plan_quarters([0.40, 0.40], **settings)
    profitable = plan_quarters([0.60, 0.60], **settings)

    assert insufficient.power_w == (0.0, 0.0)
    assert profitable.soc_pct[-1] == pytest.approx(10.0)
    assert all(10 <= soc <= 100 for soc in profitable.soc_pct)
    assert profitable.profit_eur == pytest.approx(1.2)


def test_initial_value_is_not_guessed_when_missing():
    result = plan_quarters(
        [0.80, 0.80],
        capacity_kwh=2.5,
        initial_soc_pct=100.0,
        min_soc_pct=0.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
    )

    assert result.power_w == (0.0, 0.0)


def test_planner_below_minimum_can_charge_and_discharge_without_crossing_minimum():
    result = plan_quarters(
        [0.10, 0.80],
        capacity_kwh=10.0,
        initial_soc_pct=5.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
        initial_value_eur_per_kwh=0.10,
    )

    assert result.power_w[0] < 0 < result.power_w[1]
    assert result.soc_pct[0] > 10
    # §10.23: the discharge block ends at min SOC, so its terminal slot runs at max
    # power and the SOC series clamps at min SOC.
    assert result.power_w[1] == pytest.approx(10_000.0)
    assert result.soc_pct[1] == pytest.approx(10.0)
    assert result.soc_pct[0] == pytest.approx(5 - result.power_w[0] / 4000 / 10 * 100)


def test_below_minimum_unprofitable_plan_stays_idle_at_actual_soc():
    result = plan_quarters(
        [0.80, 0.10, 0.20],
        capacity_kwh=10.0,
        initial_soc_pct=5.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
        initial_value_eur_per_kwh=0.10,
    )

    assert result.power_w == (0.0, 0.0, 0.0)
    assert result.soc_pct == (5.0, 5.0, 5.0)


def test_below_minimum_recovery_is_only_charged_once_across_cycles():
    result = plan_quarters(
        [0.10, 0.80, 0.10, 0.80],
        capacity_kwh=10.0,
        initial_soc_pct=5.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
    )

    # §10.23: every block ends on a goal (min SOC / 100 %), so all terminal slots run
    # at max power; the SOC series clamps at the goals.
    assert result.power_w == pytest.approx((-10000, 10000, -10000, 10000))
    assert result.soc_pct == pytest.approx((30, 10, 35, 10))
    assert result.profit_eur == pytest.approx(3.10)


def test_solar_cycle_below_minimum_retains_recovery_energy():
    result = plan_quarters(
        [0.50, 0.75],
        capacity_kwh=2.5,
        initial_soc_pct=6.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.20,
        export_tax_eur_per_kwh=0.11,
        solar_kwh=[1.0, 0.0],
    )

    assert result.charge_source[0] == "solar"
    # §10.23: solar charge is not boosted; the discharge block ending at min SOC runs
    # at max power and the SOC clamps at 10.
    assert result.power_w == pytest.approx((-4000, 10000))
    assert result.soc_pct == pytest.approx((46, 10))
    assert result.profit_eur == pytest.approx(0.186)


@pytest.mark.parametrize("use_power_efficiency", [False, True])
def test_randomized_below_minimum_plans_preserve_real_soc_and_discharge_limit(use_power_efficiency):
    randomizer = random.Random(827)
    for _ in range(100):
        prices = [randomizer.uniform(-0.1, 0.9) for _ in range(12)]
        initial = randomizer.uniform(0, 9.99)
        durations = [randomizer.uniform(0.02, 0.25), *([0.25] * 11)]
        solar = [randomizer.uniform(0, 1) for _ in prices]
        plan = plan_quarters(
            prices,
            capacity_kwh=20.8,
            initial_soc_pct=initial,
            min_soc_pct=10.0,
            max_power_w=10_000.0,
            efficiency=0.97,
            min_profit_eur_per_kwh=0.15,
            export_tax_eur_per_kwh=0.11,
            export_reserve_soc_pct=30.0,
            initial_value_eur_per_kwh=0.25,
            house_load_w=500.0,
            solar_kwh=solar,
            durations_hours=durations,
            use_power_efficiency=use_power_efficiency,
        )

        previous = initial
        # §10.16: below the reserve, discharge above the NOM gate is only allowed in
        # slots whose net sale price clears the floor (stored value + min profit).
        floor = 0.25 + 0.15
        for index, (power, soc, duration) in enumerate(
            zip(plan.power_w, plan.soc_pct, durations, strict=True)
        ):
            assert abs(power) <= 10_000 + 1e-7
            expected = previous + (-power * 0.97 if power < 0 else -power / 0.97) * duration / 208
            # §10.23: boosted terminal slots clamp at the goal (100 % / min SOC).
            if power < 0:
                expected = min(expected, 100.0)
            elif power > 0:
                expected = max(expected, 10.0)
            assert soc == pytest.approx(expected, abs=1e-6)
            assert 0 <= soc <= 100 + 1e-7
            if power > 0:
                assert previous > 10
                assert soc >= 10 - 1e-7
                if power > 500:
                    assert soc >= 30 - 1e-7 or prices[index] - 0.11 + 1e-9 >= floor
            previous = soc


def test_short_peak_can_discharge_part_of_existing_inventory():
    result = plan_quarters(
        [0.20, 0.80, 0.20],
        capacity_kwh=20.0,
        initial_soc_pct=100.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
        initial_value_eur_per_kwh=0.30,
    )

    assert result.power_w == pytest.approx((0, 10_000, 0))
    assert result.soc_pct[-1] == pytest.approx(87.5)
    assert result.profit_eur == pytest.approx(1.25)


def test_initial_partial_quarter_can_discharge_existing_inventory():
    result = plan_quarters(
        [0.80, -0.50],
        capacity_kwh=20.8,
        initial_soc_pct=85.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
        initial_value_eur_per_kwh=0.10,
        durations_hours=[14 / 60, 0.25],
    )

    assert result.power_w == pytest.approx((10_000.0, 0.0))


def test_partial_initial_discharge_respects_profit_and_reserve():
    settings = {
        "capacity_kwh": 20.0,
        "initial_soc_pct": 11.0,
        "min_soc_pct": 10.0,
        "max_power_w": 10_000.0,
        "efficiency": 1.0,
        "min_profit_eur_per_kwh": 0.15,
        "export_tax_eur_per_kwh": 0.0,
        "initial_value_eur_per_kwh": 0.30,
    }

    blocked = plan_quarters([0.40], **settings)
    profitable = plan_quarters([0.80], **settings)

    assert blocked.power_w == (0.0,)
    # §10.23: the slot ends at min SOC (10 %), so it runs at max power; the SOC
    # clamps at the goal and the profit is computed pre-boost.
    assert profitable.power_w == pytest.approx((10_000.0,))
    assert profitable.soc_pct[-1] == pytest.approx(10.0)
    assert profitable.profit_eur == pytest.approx(0.10)


def test_partial_sale_then_profitable_recharge_and_sale():
    result = plan_quarters(
        [0.80, 0.20, 0.70],
        capacity_kwh=5.0,
        initial_soc_pct=100.0,
        min_soc_pct=0.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
        initial_value_eur_per_kwh=0.30,
    )

    assert result.power_w == pytest.approx((10_000, -10_000, 10_000))
    assert result.profit_eur == pytest.approx(2.5)


def test_initial_inventory_can_be_sold_across_separate_peaks():
    result = plan_quarters(
        [0.80, 0.20, 0.70, 0.90],
        capacity_kwh=5.0,
        initial_soc_pct=100.0,
        min_soc_pct=0.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
        initial_value_eur_per_kwh=0.30,
    )

    assert result.power_w == pytest.approx((10_000, -10_000, 10_000, 10_000))
    assert result.profit_eur == pytest.approx(4.0)


def test_planning_fails_closed_when_search_would_be_excessive():
    with pytest.raises(ValueError, match="work limit"):
        plan_quarters(
            [0.30] * 200,
            capacity_kwh=20.0,
            initial_soc_pct=50.0,
            min_soc_pct=10.0,
            max_power_w=1.0,
            efficiency=0.95,
            min_profit_eur_per_kwh=0.15,
            export_tax_eur_per_kwh=0.0,
            initial_value_eur_per_kwh=0.30,
        )


def test_house_consumption_is_valued_at_import_price():
    settings = {
        "capacity_kwh": 2.5,
        "initial_soc_pct": 0.0,
        "min_soc_pct": 0.0,
        "max_power_w": 10_000.0,
        "efficiency": 1.0,
        "min_profit_eur_per_kwh": 0.15,
        "export_tax_eur_per_kwh": 0.11,
    }
    exported = plan_quarters([0.30, 0.50], **settings)
    consumed = plan_quarters([0.30, 0.50], house_load_w=10_000, **settings)

    assert exported.profit_eur == 0
    assert consumed.profit_eur == pytest.approx(0.50)


def test_plan_reserves_soc_for_export_but_can_use_nom_below_reserve():
    settings = {
        "capacity_kwh": 20.0,
        "initial_soc_pct": 10.0,
        "min_soc_pct": 10.0,
        "export_reserve_soc_pct": 30.0,
        "max_power_w": 10_000.0,
        "efficiency": 1.0,
        "min_profit_eur_per_kwh": 0.15,
        "export_tax_eur_per_kwh": 0.11,
    }
    without_house = plan_quarters([0.20, 0.80], house_load_w=0.0, **settings)
    with_house = plan_quarters([0.20, 0.80], house_load_w=500.0, **settings)

    assert without_house.power_w == (0.0, 0.0)
    assert with_house.power_w[1] == pytest.approx(500.0)
    assert with_house.soc_pct[-1] == pytest.approx(10.0)


def test_solar_reduces_the_household_demand_available_for_nom_below_reserve():
    plan = plan_quarters(
        [0.20, 0.80],
        capacity_kwh=20.0,
        initial_soc_pct=10.0,
        min_soc_pct=10.0,
        export_reserve_soc_pct=30.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.11,
        house_load_w=1000.0,
        solar_kwh=[0.0, 0.125],
    )

    assert plan.power_w[1] == pytest.approx(500.0)
    assert plan.soc_pct[-1] == pytest.approx(10.0)


def test_future_slots_use_their_own_export_tax():
    settings = {
        "capacity_kwh": 2.5,
        "initial_soc_pct": 0.0,
        "min_soc_pct": 0.0,
        "max_power_w": 10_000.0,
        "efficiency": 1.0,
        "min_profit_eur_per_kwh": 0.15,
        "export_tax_eur_per_kwh": 0.0,
    }
    taxed = plan_quarters([0.30, 0.50], export_taxes_eur_per_kwh=[0.0, 0.11], **settings)
    untaxed = plan_quarters([0.30, 0.50], export_taxes_eur_per_kwh=[0.11, 0.0], **settings)

    assert taxed.profit_eur == 0
    assert untaxed.profit_eur == pytest.approx(0.50)


def test_solar_charging_accounts_for_foregone_export_revenue():
    settings = {
        "capacity_kwh": 2.5,
        "initial_soc_pct": 0.0,
        "min_soc_pct": 0.0,
        "max_power_w": 10_000.0,
        "efficiency": 1.0,
        "min_profit_eur_per_kwh": 0.15,
        "export_tax_eur_per_kwh": 0.11,
        "house_load_w": 0.0,
    }
    plan = plan_quarters([0.20, 0.60], solar_kwh=[2.5, 0.0], **settings)

    assert plan.power_w == pytest.approx((-10_000, 10_000))
    assert plan.soc_pct == pytest.approx((100, 0))
    assert plan.profit_eur == pytest.approx(1.0)


def test_partially_elapsed_quarter_limits_charging_energy():
    plan = plan_quarters(
        [0.20, 0.60],
        capacity_kwh=2.5,
        initial_soc_pct=0.0,
        min_soc_pct=0.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
        durations_hours=[0.125, 0.25],
    )

    # §10.23: the discharge block ends at min SOC (0), so its terminal slot runs at
    # max power; the SOC series clamps at the goal.
    assert plan.power_w == pytest.approx((-10_000, 10_000))
    assert plan.soc_pct == pytest.approx((50, 0))
    assert plan.profit_eur == pytest.approx(0.5)


def test_solar_meets_house_demand_before_it_can_charge_the_battery():
    settings = {
        "capacity_kwh": 2.5,
        "initial_soc_pct": 0.0,
        "min_soc_pct": 0.0,
        "max_power_w": 10_000.0,
        "efficiency": 1.0,
        "min_profit_eur_per_kwh": 0.0,
        "export_tax_eur_per_kwh": 0.11,
        "house_load_w": 10_000.0,
    }
    plan = plan_quarters([0.20, 0.60], solar_kwh=[2.5, 0.0], **settings)

    assert plan.power_w == pytest.approx((-10_000, 10_000))
    assert plan.profit_eur == pytest.approx(1.0)


def test_invalid_solar_series_is_rejected():
    settings = {
        "capacity_kwh": 2.5,
        "initial_soc_pct": 0.0,
        "min_soc_pct": 0.0,
        "max_power_w": 10_000.0,
        "efficiency": 1.0,
        "min_profit_eur_per_kwh": 0.15,
        "export_tax_eur_per_kwh": 0.11,
    }
    with pytest.raises(ValueError):
        plan_quarters([0.20, 0.60], solar_kwh=[0.0], **settings)
    with pytest.raises(ValueError):
        plan_quarters([0.20, 0.60], solar_kwh=[0.0, -0.1], **settings)


def test_solar_only_cycle_does_not_buy_unprofitable_grid_energy():
    plan = plan_quarters(
        [0.50, 0.75],
        capacity_kwh=2.5,
        initial_soc_pct=0.0,
        min_soc_pct=0.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.20,
        export_tax_eur_per_kwh=0.11,
        solar_kwh=[0.25, 0.0],
    )

    # §10.23: solar charge stays surplus-capped; the discharge block ending at min
    # SOC runs at max power.
    assert plan.power_w == pytest.approx((-1000, 10_000))
    assert plan.charge_source[0] == "solar"
    assert plan.profit_eur == pytest.approx(0.0625)


def test_forecast_requires_contiguous_full_quarters():
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    start = now.replace(minute=15)
    valid = [(start, 0.30), (start + timedelta(minutes=15), 0.60)]

    assert forecast_quarters(valid, now) == valid
    assert forecast_quarters([valid[0], (start + timedelta(minutes=30), 0.60)], now) == []
    distant = [(start + timedelta(hours=1), 0.30), (start + timedelta(hours=1, minutes=15), 0.60)]
    assert forecast_quarters(distant, now) == []


def test_current_interval_uses_remaining_time_and_rejects_gaps():
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    start = now.replace(minute=0)
    forecast = [(start, 0.20), (start + timedelta(minutes=15), 0.60)]

    result = forecast_quarters_with_current(forecast, now)

    assert result[0][0] == start
    assert result[0][2] == pytest.approx(10 / 60)
    assert result[1][2] == 0.25
    assert (
        forecast_quarters_with_current([forecast[0], (start + timedelta(minutes=30), 0.60)], now)
        == []
    )


def test_future_only_forecast_can_still_generate_a_plan():
    now = datetime(2026, 11, 12, 12, 5, tzinfo=UTC)
    start = now.replace(minute=15)
    forecast = [(start, 0.20), (start + timedelta(minutes=15), 0.60)]

    assert forecast_quarters_with_current(forecast, now) == [
        (start, 0.20, 0.25),
        (start + timedelta(minutes=15), 0.60, 0.25),
    ]


def test_diagnostic_plan_is_read_only_and_exposes_quarters():
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    start = now.replace(minute=15)

    async def executor(function):
        return function()

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[(start, 0.20), (start + timedelta(minutes=15), 0.70)],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.30)),
        demand_details={
            "slots": [
                {"start": start.isoformat(), "total_w": 500.0},
                {"start": (start + timedelta(minutes=15)).isoformat(), "total_w": 500.0},
            ]
        },
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda now, source="ml": {},
        _planner_solar_source=lambda: "ml",
    )
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.11}

    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (5000, 5000))
    )

    assert data["experimental_quarter_plan"] == "experimental"
    assert coordinator.experimental_quarter_plan["export_tax_eur_kwh"] == 0
    assert len(coordinator.experimental_quarter_plan["slots"]) == 2
    assert coordinator.experimental_quarter_plan["slots"][0]["power_w"] < 0
    assert coordinator.experimental_quarter_plan["slots"][1]["power_w"] > 0
    assert coordinator.experimental_quarter_plan["slots"][1]["discharge_mode"] == "export"

    # Raise the predicted demand: the same discharge now counts as NOM.
    for slot in coordinator.demand_details["slots"]:
        slot["total_w"] = 10_000.0
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (5000, 5000))
    )
    assert coordinator.experimental_quarter_plan["slots"][1]["discharge_mode"] == "nom"


@pytest.mark.parametrize("limits", [(2220.0, 10000.0), (0.0, 10000.0), (None, None)])
def test_future_plan_uses_battery_limit_not_live_phase_limits(limits):
    now = datetime(2026, 11, 12, 12, 5, tzinfo=UTC)
    start = now.replace(minute=15)

    async def executor(function):
        return function()

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[(start, 0.20), (start + timedelta(minutes=15), 0.80)],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.30)),
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
    )
    data = {CONF_BATTERY_SOC: 10.0, "tax_used": 0.0}

    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, limits)
    )

    assert data["experimental_quarter_plan"] == "experimental"
    assert coordinator.experimental_quarter_plan["planning_power_limit_w"] == 10000
    charge, discharge = coordinator.experimental_quarter_plan["slots"]
    assert charge["power_w"] == pytest.approx(-10000.0)
    # §10.36: no terminal-slot max-power boost anymore; the discharge is limited by
    # the energy stored above min SOC (2.425 kWh charged from 10 % = min SOC):
    # (2.425 kWh * 0.97) / 0.25 h = 9409 W instead of the full 10 kW.
    assert discharge["power_w"] == pytest.approx(9409.0)
    actual = current_plan_dispatch(
        charge,
        now=start,
        soc_pct=10.0,
        min_soc_pct=10.0,
        export_reserve_soc_pct=10.0,
        max_charge_w=limits[0],
        max_discharge_w=limits[1],
        grid_import_w=0.0,
        battery_power_w=0.0,
        measurement_ages_s=(1, 1, 1, 1, 1),
        max_measurement_age_s=30.0,
    )
    if limits[0] is not None and limits[0] > 0:
        assert actual.mode == "charge"
        assert actual.power_w == limits[0]
    else:
        assert actual.mode == "idle"
    actual_discharge = current_plan_dispatch(
        discharge,
        now=start + timedelta(minutes=15),
        soc_pct=50.0,
        min_soc_pct=10.0,
        export_reserve_soc_pct=10.0,
        max_charge_w=10000.0,
        max_discharge_w=1234.0,
        grid_import_w=0.0,
        battery_power_w=0.0,
        measurement_ages_s=(1, 1, 1, 1, 1),
        max_measurement_age_s=30.0,
    )
    assert actual_discharge.mode == "discharge"
    # The planned 9409 W is still above the live 1234 W limit, so dispatch caps there.
    assert actual_discharge.power_w == 1234.0


def test_long_forecast_near_quarter_end_ignores_temporary_phase_cap():
    start = datetime(2026, 11, 12, 12, 0, tzinfo=UTC)
    now = start + timedelta(minutes=14)

    async def executor(function):
        return function()

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[
            (start + timedelta(minutes=15 * index), 0.20 if index < 40 else 0.80)
            for index in range(99)
        ],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.10)),
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
    )
    data = {CONF_BATTERY_SOC: 12.0, "tax_used": 0.0}

    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (2100, 10000))
    )

    assert data["experimental_quarter_plan"] == "experimental"
    assert len(coordinator.experimental_quarter_plan["slots"]) == 99
    assert coordinator.experimental_quarter_plan["planning_power_limit_w"] == 10000


@pytest.mark.parametrize(
    ("power", "limits", "expected_soc"),
    [
        (-6000.0, (2220.0, 10000.0), 50.0 + 2220 * 10 / 60 / 1000 * 0.97 / 20.8 * 100),
        (6000.0, (10000.0, 2220.0), 50.0 - 2220 * 10 / 60 / 1000 / 0.97 / 20.8 * 100),
        (-6000.0, (0.0, None), 50.0),
        (0.0, (None, None), 50.0),
    ],
)
def test_current_commitment_uses_live_limit_but_future_plan_uses_10kw(power, limits, expected_soc):
    start = datetime(2026, 11, 12, 12, 0, tzinfo=UTC)
    now = start + timedelta(minutes=5)

    async def executor(function):
        return function()

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[
            (start, 0.40),
            (start + timedelta(minutes=15), 0.20),
            (start + timedelta(minutes=30), 0.80),
        ],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.80)),
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
        experimental_quarter_plan={
            "slots": [{
                "forecast_start": start.isoformat(),
                "price_eur_kwh": 0.40,
                "export_tax_eur_kwh": 0.0,
                "power_w": power,
                "charge_source": "grid" if power < 0 else "none",
                "discharge_mode": "export" if power > 0 else "none",
            }],
        },
    )
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.0}

    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, limits)
    )

    assert data["experimental_quarter_plan"] == "experimental"
    active, charge, discharge = coordinator.experimental_quarter_plan["slots"]
    assert active["power_w"] == power
    assert active["soc_pct"] == pytest.approx(expected_soc, abs=0.01)
    assert charge["power_w"] == pytest.approx(-10000.0)
    # §10.36: the discharge gate uses the cheapest stored cost layer (the 0.20
    # charge at ~0.206/kWh), so the 0.80 slot clears it by ~0.594 >= 0.15 and the
    # planner discharges at full power (was 9409.0 under the DP, 0.0 with an
    # average-cost gate).
    assert discharge["power_w"] == pytest.approx(10000.0)


@pytest.mark.parametrize(
    ("power", "limits"),
    [(-6000.0, (None, 10000.0)), (6000.0, (10000.0, None))],
)
def test_unknown_active_direction_limit_blocks_soc_projection(power, limits):
    start = datetime(2026, 11, 12, 12, 0, tzinfo=UTC)
    now = start + timedelta(minutes=5)
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[(start, 0.40), (start + timedelta(minutes=15), 0.80)],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.30)),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
        experimental_quarter_plan={"slots": [{
            "forecast_start": start.isoformat(),
            "price_eur_kwh": 0.40,
            "export_tax_eur_kwh": 0.0,
            "power_w": power,
        }]},
    )
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.0}

    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, limits)
    )

    assert data["experimental_quarter_plan"] == "unavailable"


@pytest.mark.parametrize(
    ("power", "source", "mode", "projected_soc", "future_soc"),
    [
        # §10.36: the -0.50 future slot qualifies as a dip, so the marginal planner
        # charges there at max power (headroom-limited for the charging case):
        # 80.04 % + 2.425 kWh / 20.8 kWh * 100 = 91.7 %.
        (
            6000.0,
            "none",
            "export",
            85.0 - 6000 * 10 / 60 / 1000 / 0.97 / 20.8 * 100,
            91.7,
        ),
        # 89.66 % + headroom-limited 8866 W * 0.97 * 0.25 h = 100.0 % (full).
        (
            -6000.0,
            "grid",
            "none",
            85.0 + 6000 * 10 / 60 / 1000 * 0.97 / 20.8 * 100,
            100.0,
        ),
        # 85.0 % + 2.425 kWh / 20.8 kWh * 100 = 96.66 %.
        (0.0, "none", "none", 85.0, 96.66),
    ],
)
def test_replanning_keeps_active_quarter_and_projects_its_soc(
    power, source, mode, projected_soc, future_soc
):
    start = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    now = start + timedelta(minutes=5)

    async def executor(function):
        return function()

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[(start, 0.80), (start + timedelta(minutes=15), -0.50)],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.10)),
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
        experimental_quarter_plan={
            "minimum_earnings_eur_kwh": 0.15,
            "slots": [{
                "start": start.isoformat(),
                "forecast_start": start.isoformat(),
                "duration_hours": 0.25,
                "price_eur_kwh": 0.80,
                "export_tax_eur_kwh": 0.0,
                "power_w": power,
                "charge_source": source,
                "discharge_mode": mode,
            }],
        },
    )
    data = {CONF_BATTERY_SOC: 85.0, "tax_used": 0.0}

    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )

    active, future = coordinator.experimental_quarter_plan["slots"]
    assert active["power_w"] == power
    assert active["charge_source"] == source
    assert active["discharge_mode"] == mode
    assert active["soc_pct"] == pytest.approx(projected_soc, abs=0.01)
    # The future slot carries its own projected SOC: the marginal planner charges
    # at the negative-price quarter, so it no longer equals the active SOC.
    assert future["soc_pct"] == pytest.approx(future_soc, abs=0.01)

    for earnings in (0.12, 0.16, 0.20):
        coordinator.settings[SET_MIN_EARNINGS] = earnings
        asyncio.run(
            NexusCoordinator._async_experimental_quarter_plan(
                coordinator, data, now, (10000, 10000)
            )
        )
        assert data["experimental_quarter_plan"] == "experimental"
        assert coordinator.experimental_quarter_plan["minimum_earnings_eur_kwh"] == earnings
        assert coordinator.experimental_quarter_plan["slots"][0]["power_w"] == power
        assert coordinator.experimental_quarter_plan["slots"][0]["soc_pct"] == pytest.approx(
            projected_soc, abs=0.01
        )

    coordinator.settings[SET_MIN_EARNINGS] = 0.15
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    assert coordinator.experimental_quarter_plan["slots"][0]["power_w"] == power

    # A changed current price drops the stale commitment and replans fresh against
    # the current forecast instead of staying unavailable; the execution side
    # (_planner_action) still rejects quotes that do not match the live price.
    coordinator.price_forecast[0] = (start, 0.90)
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    assert data["experimental_quarter_plan"] == "experimental"
    assert coordinator._quarter_commitment is not None
    assert coordinator._quarter_commitment["price_eur_kwh"] == 0.90
    coordinator.experimental_quarter_plan = {}
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    assert data["experimental_quarter_plan"] == "experimental"

    coordinator.price_forecast[0] = (start, 0.80)
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    next_power = coordinator.experimental_quarter_plan["slots"][1]["power_w"]
    coordinator.price_forecast.append((start + timedelta(minutes=30), 0.90))
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(
            coordinator, data, start + timedelta(minutes=15), (10000, 10000)
        )
    )
    assert coordinator.experimental_quarter_plan["slots"][0]["power_w"] == next_power


def test_changed_earnings_reoptimizes_future_quarters():
    start = datetime(2026, 11, 12, 20, 0, tzinfo=UTC)
    now = start + timedelta(minutes=5)

    async def executor(function):
        return function()

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[
            (start, 0.40),
            (start + timedelta(minutes=15), 0.20),
            (start + timedelta(minutes=30), 0.34),
        ],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.30)),
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
        experimental_quarter_plan={
            "minimum_earnings_eur_kwh": 0.15,
            "slots": [{
                "forecast_start": start.isoformat(),
                "price_eur_kwh": 0.40,
                "export_tax_eur_kwh": 0.0,
                "power_w": 0.0,
                "charge_source": "none",
                "discharge_mode": "none",
            }],
        },
    )
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.0}

    def replan():
        asyncio.run(
            NexusCoordinator._async_experimental_quarter_plan(
                coordinator, data, now, (10000, 10000)
            )
        )
        return coordinator.experimental_quarter_plan["slots"]

    assert [slot["power_w"] for slot in replan()] == [0, 0, 0]
    coordinator.settings[SET_MIN_EARNINGS] = 0.12
    active, charge, discharge = replan()
    assert data["experimental_quarter_plan"] == "experimental"
    assert coordinator.experimental_quarter_plan["minimum_earnings_eur_kwh"] == 0.12
    assert active["power_w"] == 0
    # §10.36: the 0.20 dip qualifies (0.34 - 0.20/0.97 = 0.134 >= 0.12), so the
    # planner charges; the 0.34 sale then clears the cheapest stored layer
    # (~0.206/kWh) by 0.134 >= 0.12, so it discharges too.
    assert charge["power_w"] < 0
    assert discharge["power_w"] > 0
    # At 0.05 the same margins clear as well: charge + discharge.
    coordinator.settings[SET_MIN_EARNINGS] = 0.05
    active, charge, discharge = replan()
    assert charge["power_w"] < 0 < discharge["power_w"]
    coordinator.settings[SET_MIN_EARNINGS] = 0.16
    assert [slot["power_w"] for slot in replan()] == [0, 0, 0]


def test_changing_earnings_requests_immediate_refresh_without_enabling_control():
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        entry=SimpleNamespace(entry_id="test"),
        settings={SET_MIN_EARNINGS: 0.15, SET_CONTROL_ENABLED: False},
        _quarter_refresh_pending=False,
        async_refresh=AsyncMock(),
    )
    coordinator.set_setting = lambda key, value: NexusCoordinator.set_setting(
        coordinator, key, value
    )
    description = next(setting for setting in SETTINGS if setting.key == SET_MIN_EARNINGS)
    entity = NexusSettingNumber(coordinator, description)
    entity.async_write_ha_state = lambda: None

    asyncio.run(entity.async_set_native_value(0.12))

    assert coordinator.settings[SET_MIN_EARNINGS] == 0.12
    assert coordinator.settings[SET_CONTROL_ENABLED] is False
    assert coordinator._quarter_refresh_pending is True
    coordinator.async_refresh.assert_awaited_once()

    coordinator._quarter_refresh_pending = False
    coordinator.async_refresh.reset_mock()
    asyncio.run(entity.async_set_native_value(0.12))
    assert coordinator._quarter_refresh_pending is False
    coordinator.async_refresh.assert_not_awaited()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (SET_MIN_DISCHARGE_SOC, 11.0),
        (SET_MIN_EARNINGS, 0.12),
        (SET_EXPORT_INCLUDES_TAX, True),
        (SET_TAX, 0.12),
        (SET_RESERVED_ROOM, 900.0),
    ],
)
def test_restored_planner_settings_request_a_fresh_plan(key, value):
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        settings=dict(SETTING_DEFAULTS),
        _quarter_refresh_pending=False,
    )

    NexusCoordinator.set_setting(coordinator, key, value)

    assert coordinator.settings[key] == value
    assert coordinator._quarter_refresh_pending is True


@pytest.mark.parametrize(
    ("soc", "limit", "projected_soc", "future_soc"),
    [
        # §10.36: the -0.50 future slot is a qualifying dip, so the marginal planner
        # charges at max power: 83.35 % + 2.425 kWh / 20.8 kWh * 100 = 95.01 %.
        (85.0, 2000, 85.0 - 2000 * 10 / 60 / 1000 / 0.97 / 20.8 * 100, 95.01),
        # The export below the 30 % reserve is capped at the reserve; the dip then
        # charges max power: 30.0 % + 11.66 % = 41.66 %.
        (31.0, 10000, 30.0, 41.66),
    ],
)
def test_retained_export_projection_respects_power_cap_and_reserve(
    soc, limit, projected_soc, future_soc
):
    start = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    now = start + timedelta(minutes=5)

    async def executor(function):
        return function()

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[(start, 0.80), (start + timedelta(minutes=15), -0.50)],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: False,
            SET_TAX: 0.11,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.10)),
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
        experimental_quarter_plan={
            "minimum_earnings_eur_kwh": 0.15,
            "slots": [{
                "forecast_start": start.isoformat(),
                "price_eur_kwh": 0.80,
                "export_tax_eur_kwh": export_deduction(0.80, 0.11),
                "power_w": 6000.0,
                "charge_source": "none",
                "discharge_mode": "export",
            }],
        },
    )
    data = {CONF_BATTERY_SOC: soc, "tax_used": 0.11}

    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (limit, limit))
    )

    active, future = coordinator.experimental_quarter_plan["slots"]
    assert active["power_w"] == 6000.0
    assert active["soc_pct"] == pytest.approx(projected_soc, abs=0.01)
    # The future slot projects its own SOC after the marginal charge at -0.50.
    assert future["soc_pct"] == pytest.approx(future_soc, abs=0.01)


def test_planner_measurement_age_uses_reports_not_only_state_changes():
    now = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    keys = (
        CONF_GRID_POWER_L1,
        CONF_GRID_POWER_L2,
        CONF_GRID_POWER_L3,
        CONF_BATTERY_SOC,
        CONF_BATTERY_POWER,
    )
    states = {
        key: SimpleNamespace(
            state="10",
            last_reported=now - timedelta(seconds=5),
            last_updated=now - timedelta(hours=2),
        )
        for key in keys
    }
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        configured_entity_id=lambda key: key,
        hass=SimpleNamespace(states=states),
    )

    assert NexusCoordinator._planner_measurement_ages(coordinator, now) == (5, 5, 5, 5, 5)
    states[CONF_BATTERY_POWER].state = "unavailable"
    assert NexusCoordinator._planner_measurement_ages(coordinator, now) is None


def test_coordinator_rejects_stale_plan_and_changed_current_price():
    now = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    slot = {
        "start": now.isoformat(),
        "forecast_start": now.isoformat(),
        "duration_hours": 0.25,
        "price_eur_kwh": 0.50,
        "export_tax_eur_kwh": export_deduction(0.50, 0.11),
        "power_w": 5000.0,
        "discharge_mode": "export",
    }
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        experimental_quarter_plan={
            "generated_at": now.isoformat(),
            "minimum_earnings_eur_kwh": 0.15,
            "slots": [slot],
        },
        _quarter_status="experimental",
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: False,
            SET_TAX: 0.11,
            SET_PLAN_INTERVAL_S: 300,
        },
        sample_estimator=SimpleNamespace(interval_s=10),
        price_forecast=[(now, 0.50)],
        price_forecast_taxes={},
        _planner_measurement_ages=lambda moment: (1, 1, 1, 1, 1),
    )
    data = {CONF_BATTERY_SOC: 80.0, CONF_ELECTRICITY_PRICE: 0.50}

    def action(moment, values=data):
        return NexusCoordinator._planner_action(
            coordinator, values, moment, (100.0, 100.0, 100.0), 0.0, (3000.0, 3000.0)
        )

    assert action(now).power_w == 3000.0
    mismatch = action(now, {**data, CONF_ELECTRICITY_PRICE: 0.60})
    assert (mismatch.mode, mismatch.reason) == ("idle", "planner_price_mismatch")
    assert action(now + timedelta(seconds=300)).mode == "discharge"
    assert action(now + timedelta(seconds=361)).mode == "idle"
    coordinator._planner_measurement_ages = lambda moment: (121, 122, 123, 1, 1)
    assert action(now).mode == "idle"


def test_earnings_change_keeps_only_committed_current_slot_usable():
    start = datetime(2026, 11, 12, 20, 0, tzinfo=UTC)
    now = start + timedelta(minutes=5)
    slot = {
        "start": start.isoformat(),
        "forecast_start": start.isoformat(),
        "duration_hours": 0.25,
        "price_eur_kwh": 0.50,
        "export_tax_eur_kwh": 0.0,
        "power_w": 5000.0,
        "charge_source": "none",
        "discharge_mode": "export",
    }
    future = {
        **slot,
        "start": (start + timedelta(minutes=15)).isoformat(),
        "forecast_start": (start + timedelta(minutes=15)).isoformat(),
    }
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        experimental_quarter_plan={
            "generated_at": start.isoformat(),
            "minimum_earnings_eur_kwh": 0.15,
            "slots": [slot, future],
        },
        _quarter_commitment=slot.copy(),
        _quarter_status="experimental",
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.12,
            SET_EXPORT_INCLUDES_TAX: True,
            SET_TAX: 0.11,
        },
        sample_estimator=SimpleNamespace(interval_s=10),
        price_forecast=[(start, 0.50), (start + timedelta(minutes=15), 0.50)],
        price_forecast_taxes={},
        _planner_measurement_ages=lambda moment: (1, 1, 1, 1, 1),
    )
    data = {CONF_BATTERY_SOC: 80.0, CONF_ELECTRICITY_PRICE: 0.50}

    def action(moment, values=data):
        return NexusCoordinator._planner_action(
            coordinator, values, moment, (100.0, 100.0, 100.0), 0.0, (3000.0, 3000.0)
        )

    assert action(now).power_w == 3000.0
    assert action(now, {**data, CONF_BATTERY_SOC: 10.0}).mode == "idle"
    assert action(now, {**data, CONF_ELECTRICITY_PRICE: 0.60}).mode == "idle"
    assert action(start + timedelta(minutes=15)).mode == "idle"
    coordinator._planner_measurement_ages = lambda moment: (121, 122, 123, 1, 1)
    assert action(now).mode == "idle"
    coordinator._planner_measurement_ages = lambda moment: (1, 1, 1, 1, 1)
    coordinator.settings[SET_EXPORT_INCLUDES_TAX] = False
    assert action(now).mode == "idle"
    coordinator.settings[SET_EXPORT_INCLUDES_TAX] = True
    coordinator.price_forecast[0] = (start, 0.51)
    assert action(now).mode == "idle"
    coordinator.price_forecast[0] = (start, 0.50)
    coordinator._quarter_commitment["power_w"] = 4000.0
    assert action(now).mode == "idle"


def test_coordinator_export_reserve_follows_tax_policy():
    now = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    slot = {
        "start": now.isoformat(),
        "forecast_start": now.isoformat(),
        "duration_hours": 0.25,
        "price_eur_kwh": 0.50,
        "export_tax_eur_kwh": 0.0,
        "power_w": 5000.0,
        "discharge_mode": "export",
    }
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        experimental_quarter_plan={
            "generated_at": now.isoformat(),
            "minimum_earnings_eur_kwh": 0.15,
            "slots": [slot],
        },
        _quarter_status="experimental",
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
            SET_TAX: 0.11,
        },
        sample_estimator=SimpleNamespace(interval_s=10),
        price_forecast=[(now, 0.50)],
        price_forecast_taxes={},
        _planner_measurement_ages=lambda moment: (1, 1, 1, 1, 1),
    )
    data = {CONF_BATTERY_SOC: 20.0, CONF_ELECTRICITY_PRICE: 0.50}

    def action():
        return NexusCoordinator._planner_action(
            coordinator, data, now, (100.0, 100.0, 100.0), 0.0, (3000.0, 3000.0)
        )

    assert action().mode == "discharge"
    data[CONF_BATTERY_SOC] = 10.0
    assert action().mode == "idle"
    data[CONF_BATTERY_SOC] = 20.0
    coordinator.settings[SET_EXPORT_INCLUDES_TAX] = False
    slot["export_tax_eur_kwh"] = 0.11
    assert action().mode == "idle"


def test_diagnostic_planner_uses_conditional_export_reserve():
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    start = now.replace(minute=15)

    async def executor(function):
        return function()

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[(start, 0.20), (start + timedelta(minutes=15), 0.70)],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
            SET_TAX: 0.11,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.60)),
        demand_details={
            "slots": [
                {"start": start.isoformat(), "total_w": 500.0},
                {"start": (start + timedelta(minutes=15)).isoformat(), "total_w": 500.0},
            ]
        },
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
    )
    data = {CONF_BATTERY_SOC: 10.0, "tax_used": 0.11}

    def run():
        asyncio.run(
            NexusCoordinator._async_experimental_quarter_plan(
                coordinator, data, now, (10000, 10000)
            )
        )
        return coordinator.experimental_quarter_plan["slots"][1]["power_w"]

    assert run() > 500
    # §10.36.3: in 2027 mode below the reserve there is no discharge at all unless
    # the price clears the §10.16 floor (stored value 0.60 + 0.15 = 0.75; here
    # price - tax = 0.469), so the NOM-below-reserve discharge is gone.
    # §10.36.11: NOM discharge is not capped by the predicted house demand (NOM is
    # NOM), so in 2027 mode the discharge runs at (energy-limited) full power.
    coordinator.settings[SET_EXPORT_INCLUDES_TAX] = False
    assert run() > 500


@pytest.mark.parametrize("active_power", [None, 6000.0, -1000.0])
def test_coordinator_plans_from_actual_below_minimum_soc(active_power):
    start = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    now = start + timedelta(minutes=5)

    async def executor(function):
        return function()

    existing = {}
    if active_power is not None:
        existing = {
            "minimum_earnings_eur_kwh": 0.15,
            "slots": [{
                "forecast_start": start.isoformat(),
                "price_eur_kwh": 0.80,
                "export_tax_eur_kwh": 0.0,
                "power_w": active_power,
                "charge_source": "grid" if active_power < 0 else "none",
                "discharge_mode": "export" if active_power > 0 else "none",
            }],
        }
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[
            (start, 0.80),
            (start + timedelta(minutes=15), 0.10),
            (start + timedelta(minutes=30), 0.80),
        ],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
            SET_TAX: 0.11,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.10)),
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
        experimental_quarter_plan=existing,
    )
    data = {CONF_BATTERY_SOC: 5.0, "tax_used": 0.0}

    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )

    assert data["experimental_quarter_plan"] == "experimental"
    active, charge, discharge = coordinator.experimental_quarter_plan["slots"]
    assert active["power_w"] == (active_power or 0.0)
    expected_soc = 5.0 + (1000 * 10 / 60 / 1000 * 0.97 / 20.8 * 100 if active_power == -1000 else 0)
    assert active["soc_pct"] == pytest.approx(expected_soc, abs=0.01)
    assert charge["power_w"] < 0 < discharge["power_w"]
    assert discharge["soc_pct"] >= 10
    if active_power == 6000:
        action = current_plan_dispatch(
            active,
            now=now,
            soc_pct=5.0,
            min_soc_pct=10.0,
            export_reserve_soc_pct=10.0,
            max_charge_w=10000.0,
            max_discharge_w=10000.0,
            grid_import_w=500.0,
            battery_power_w=0.0,
            measurement_ages_s=(1, 1, 1, 1, 1),
            max_measurement_age_s=30,
        )
        assert action.mode == "idle"


def test_coordinator_rejects_a_future_tariff_as_the_current_slot():
    now = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    future = now + timedelta(minutes=15)
    slot = {
        "start": now.isoformat(),
        "forecast_start": future.isoformat(),
        "duration_hours": 0.25,
        "price_eur_kwh": 0.50,
        "export_tax_eur_kwh": export_deduction(0.50, 0.11),
        "power_w": 5000.0,
        "discharge_mode": "export",
    }
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        experimental_quarter_plan={
            "generated_at": now.isoformat(),
            "minimum_earnings_eur_kwh": 0.15,
            "slots": [slot],
        },
        _quarter_status="experimental",
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: False,
            SET_TAX: 0.11,
        },
        sample_estimator=SimpleNamespace(interval_s=10),
        price_forecast=[(future, 0.50)],
        price_forecast_taxes={},
        _planner_measurement_ages=lambda moment: (1, 1, 1, 1, 1),
    )

    result = NexusCoordinator._planner_action(
        coordinator,
        {CONF_BATTERY_SOC: 80.0, CONF_ELECTRICITY_PRICE: 0.50},
        now,
        (100.0, 100.0, 100.0),
        0.0,
        (3000.0, 3000.0),
    )

    assert result.mode == "idle"


def test_coordinator_rejects_plan_when_future_price_changes():
    now = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    future = now + timedelta(minutes=15)
    slots = [
        {
            "start": now.isoformat(),
            "forecast_start": now.isoformat(),
            "duration_hours": 0.25,
            "price_eur_kwh": 0.50,
            "export_tax_eur_kwh": export_deduction(0.50, 0.11),
            "power_w": 5000.0,
            "discharge_mode": "export",
        },
        {
            "start": future.isoformat(),
            "forecast_start": future.isoformat(),
            "duration_hours": 0.25,
            "price_eur_kwh": 0.70,
            "export_tax_eur_kwh": export_deduction(0.70, 0.11),
            "power_w": 0.0,
        },
    ]
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        experimental_quarter_plan={
            "generated_at": now.isoformat(),
            "minimum_earnings_eur_kwh": 0.15,
            "slots": slots,
        },
        _quarter_status="experimental",
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: False,
            SET_TAX: 0.11,
        },
        sample_estimator=SimpleNamespace(interval_s=10),
        price_forecast=[(now, 0.50), (future, 0.70)],
        price_forecast_taxes={},
        _planner_measurement_ages=lambda moment: (1, 1, 1, 1, 1),
    )
    data = {CONF_BATTERY_SOC: 80.0, CONF_ELECTRICITY_PRICE: 0.50}

    def action():
        return NexusCoordinator._planner_action(
            coordinator, data, now, (100.0, 100.0, 100.0), 0.0, (3000.0, 3000.0)
        )

    assert action().mode == "discharge"
    coordinator.price_forecast = [(now, 0.50), (future, 0.40)]
    assert action().mode == "idle"


def test_coordinator_rejects_changed_tax_or_minimum_earnings():
    now = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    slot = {
        "start": now.isoformat(),
        "forecast_start": now.isoformat(),
        "duration_hours": 0.25,
        "price_eur_kwh": 0.50,
        "export_tax_eur_kwh": export_deduction(0.50, 0.11),
        "power_w": 5000.0,
        "discharge_mode": "export",
    }
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        experimental_quarter_plan={
            "generated_at": now.isoformat(),
            "minimum_earnings_eur_kwh": 0.15,
            "slots": [slot],
        },
        _quarter_status="experimental",
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: False,
            SET_TAX: 0.11,
        },
        sample_estimator=SimpleNamespace(interval_s=10),
        price_forecast=[(now, 0.50)],
        price_forecast_taxes={},
        _planner_measurement_ages=lambda moment: (1, 1, 1, 1, 1),
    )
    data = {CONF_BATTERY_SOC: 80.0, CONF_ELECTRICITY_PRICE: 0.50}

    def action():
        return NexusCoordinator._planner_action(
            coordinator, data, now, (100.0, 100.0, 100.0), 0.0, (3000.0, 3000.0)
        )

    assert action().mode == "discharge"
    coordinator.settings[SET_MIN_EARNINGS] = 0.20
    assert action().mode == "idle"
    coordinator.settings[SET_MIN_EARNINGS] = 0.15
    coordinator.settings[SET_EXPORT_INCLUDES_TAX] = True
    assert action().mode == "idle"
    coordinator.settings[SET_EXPORT_INCLUDES_TAX] = False
    coordinator.price_forecast_taxes[now] = 0.12
    assert action().mode == "idle"


def test_override_uses_safe_planner_action_instead_of_existing_strategy():
    actuator = SimpleNamespace(async_apply=AsyncMock(return_value="idle"))
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        settings={
            SET_CONTROL_ENABLED: True,
            SET_DIRECTION_DELAY: 60,
        },
        _manual_mode=None,
        _controlled_samples=0,
        _grid_samples=1,
        _control_status="enabled",
        _control_was_on=False,
        _pid_memory=None,
        sample_estimator=SimpleNamespace(interval_s=10),
        _planner_action=lambda *args: DispatchPlan("idle", 0, "planner_unavailable_or_stale"),
        _get_actuator=lambda: actuator,
    )

    asyncio.run(
        NexusCoordinator._async_control(
            coordinator,
            {},
            (100.0, 100.0, 100.0),
            0.0,
            (5000.0, 5000.0),
        )
    )

    assert actuator.async_apply.await_args.args[:2] == ("idle", 0.0)


def test_planner_watchdog_stops_without_a_new_grid_sample():
    actuator = SimpleNamespace(async_apply=AsyncMock(return_value="idle"))
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        settings={SET_CONTROL_ENABLED: True, SET_DIRECTION_DELAY: 60},
        _manual_mode=None,
        _controlled_samples=1,
        _grid_samples=1,
        _control_status="holding",
        _control_was_on=True,
        _pid_memory=None,
        sample_estimator=SimpleNamespace(interval_s=10),
        _planner_action=lambda *args: DispatchPlan("idle", 0, "planner_unavailable_or_stale"),
        _get_actuator=lambda: actuator,
    )

    asyncio.run(
        NexusCoordinator._async_control(
            coordinator,
            {},
            (100.0, 100.0, 100.0),
            0.0,
            (5000.0, 5000.0),
        )
    )

    assert actuator.async_apply.await_args.args[:2] == ("idle", 0.0)


def test_planner_watchdog_does_not_rewrite_a_valid_command_without_new_sample():
    actuator = SimpleNamespace(async_apply=AsyncMock(return_value="holding"))
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        settings={SET_CONTROL_ENABLED: True, SET_DIRECTION_DELAY: 60},
        _manual_mode=None,
        _controlled_samples=1,
        _grid_samples=1,
        _control_status="holding",
        _control_was_on=True,
        _pid_memory=None,
        sample_estimator=SimpleNamespace(interval_s=10),
        _planner_action=lambda *args: DispatchPlan("discharge", 500, "planned_export"),
        _get_actuator=lambda: actuator,
        data={"control_mode": "discharge", "control_power": 500.0},
    )
    data = {}

    asyncio.run(
        NexusCoordinator._async_control(
            coordinator,
            data,
            (100.0, 100.0, 100.0),
            0.0,
            (5000.0, 5000.0),
        )
    )

    actuator.async_apply.assert_not_awaited()
    assert data["control_mode"] == "discharge"
    assert data["control_power"] == 500.0


def test_offline_override_chain_stops_when_measurements_become_stale(monkeypatch):
    now = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now)
    actuator, hass = _actuator()
    slot = {
        "start": now.isoformat(),
        "forecast_start": now.isoformat(),
        "duration_hours": 0.25,
        "price_eur_kwh": 0.50,
        "export_tax_eur_kwh": export_deduction(0.50, 0.11),
        "power_w": 5000.0,
        "discharge_mode": "export",
    }
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        experimental_quarter_plan={
            "generated_at": now.isoformat(),
            "minimum_earnings_eur_kwh": 0.15,
            "slots": [slot],
        },
        _quarter_status="experimental",
        settings={
            SET_CONTROL_ENABLED: True,
            SET_DIRECTION_DELAY: 60,
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: False,
            SET_TAX: 0.11,
        },
        _manual_mode=None,
        _controlled_samples=0,
        _grid_samples=1,
        _control_status="enabled",
        _control_was_on=False,
        _pid_memory=None,
        sample_estimator=SimpleNamespace(interval_s=10),
        price_forecast=[(now, 0.50)],
        price_forecast_taxes={},
        _planner_measurement_ages=lambda moment: (1, 1, 1, 1, 1),
        _get_actuator=lambda: actuator,
    )
    coordinator._planner_action = lambda *args: NexusCoordinator._planner_action(coordinator, *args)
    data = {CONF_BATTERY_SOC: 80.0, CONF_ELECTRICITY_PRICE: 0.50}

    asyncio.run(
        NexusCoordinator._async_control(
            coordinator, data, (100.0, 100.0, 100.0), 0.0, (3000.0, 3000.0)
        )
    )
    assert _calls(hass)[-2:] == [
        ("number", "set_value", {"entity_id": "number.dp", "value": 3000}),
        ("switch", "turn_on", {"entity_id": "switch.d"}),
    ]

    coordinator._grid_samples += 1
    coordinator._planner_measurement_ages = lambda moment: (121, 122, 123, 1, 1)
    asyncio.run(
        NexusCoordinator._async_control(
            coordinator, data, (100.0, 100.0, 100.0), 0.0, (3000.0, 3000.0)
        )
    )
    assert _calls(hass)[-2:] == [
        ("number", "set_value", {"entity_id": "number.dp", "value": 0}),
        ("solis_modbus", "solis_stop_force_charge_discharge", {}),
    ]


def test_offline_watchdog_stops_after_reports_expire_without_grid_event(monkeypatch):
    start = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    clock = [start]
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock[0])
    actuator, hass = _actuator()
    slot = {
        "start": start.isoformat(),
        "forecast_start": start.isoformat(),
        "duration_hours": 0.25,
        "price_eur_kwh": 0.50,
        "export_tax_eur_kwh": export_deduction(0.50, 0.11),
        "power_w": 5000.0,
        "discharge_mode": "export",
    }
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        experimental_quarter_plan={
            "generated_at": start.isoformat(),
            "minimum_earnings_eur_kwh": 0.15,
            "slots": [slot],
        },
        _quarter_status="experimental",
        settings={
            SET_CONTROL_ENABLED: True,
            SET_DIRECTION_DELAY: 60,
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: False,
            SET_TAX: 0.11,
        },
        _manual_mode=None,
        _controlled_samples=0,
        _grid_samples=1,
        _control_status="enabled",
        _control_was_on=False,
        _pid_memory=None,
        sample_estimator=SimpleNamespace(interval_s=10),
        price_forecast=[(start, 0.50)],
        price_forecast_taxes={},
        _planner_measurement_ages=lambda moment: ((moment - start).total_seconds(),) * 5,
        _get_actuator=lambda: actuator,
    )
    coordinator._planner_action = lambda *args: NexusCoordinator._planner_action(coordinator, *args)
    data = {CONF_BATTERY_SOC: 80.0, CONF_ELECTRICITY_PRICE: 0.50}

    asyncio.run(
        NexusCoordinator._async_control(
            coordinator, data, (100.0, 100.0, 100.0), 0.0, (3000.0, 3000.0)
        )
    )
    assert _calls(hass)[-1] == ("switch", "turn_on", {"entity_id": "switch.d"})

    clock[0] += timedelta(seconds=121)
    asyncio.run(
        NexusCoordinator._async_control(
            coordinator, data, (100.0, 100.0, 100.0), 0.0, (3000.0, 3000.0)
        )
    )
    assert _calls(hass)[-2:] == [
        ("number", "set_value", {"entity_id": "number.dp", "value": 0}),
        ("solis_modbus", "solis_stop_force_charge_discharge", {}),
    ]


def test_manual_override_keeps_priority_over_planner():
    actuator = SimpleNamespace(async_apply=AsyncMock(return_value="mode_started"))
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        settings={
            SET_CONTROL_ENABLED: True,
            SET_DIRECTION_DELAY: 60,
        },
        _manual_mode="charge",
        _manual_until=float("inf"),
        _manual_command=AsyncMock(
            return_value=(DispatchPlan("charge", 1000, "manual_override"), "manual_override")
        ),
        _controlled_samples=0,
        _grid_samples=1,
        _control_status="enabled",
        _control_was_on=False,
        _pid_memory=None,
        sample_estimator=SimpleNamespace(interval_s=10),
        _planner_action=lambda *args: DispatchPlan("idle", 0, "planner_unavailable_or_stale"),
        _get_actuator=lambda: actuator,
    )

    asyncio.run(
        NexusCoordinator._async_control(
            coordinator,
            {},
            (100.0, 100.0, 100.0),
            0.0,
            (5000.0, 5000.0),
        )
    )

    assert actuator.async_apply.await_args.args[:2] == ("charge", 1000)


def test_disabling_battery_control_releases_battery():
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        settings={SET_CONTROL_ENABLED: True},
        _quarter_refresh_pending=True,
        _manual_mode=None,
        _async_release=AsyncMock(),
        async_refresh=AsyncMock(),
    )

    asyncio.run(NexusCoordinator.async_set_control(coordinator, False))

    assert coordinator.settings[SET_CONTROL_ENABLED] is False
    assert coordinator._quarter_refresh_pending is False
    coordinator._async_release.assert_awaited_once()


def test_control_error_disables_control():
    actuator = SimpleNamespace(
        async_apply=AsyncMock(side_effect=actuator_module.ActuatorError("error"))
    )
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        settings={SET_CONTROL_ENABLED: True, SET_DIRECTION_DELAY: 60},
        _quarter_refresh_pending=True,
        _manual_mode=None,
        _controlled_samples=0,
        _grid_samples=1,
        _control_status="enabled",
        _control_was_on=False,
        _pid_memory=None,
        sample_estimator=SimpleNamespace(interval_s=10),
        _planner_action=lambda *args: DispatchPlan("charge", 1000, "planned_grid_charge"),
        _get_actuator=lambda: actuator,
        _async_release=AsyncMock(),
    )

    asyncio.run(
        NexusCoordinator._async_control(
            coordinator,
            {},
            (100.0, 100.0, 100.0),
            0.0,
            (5000.0, 5000.0),
        )
    )

    assert coordinator.settings[SET_CONTROL_ENABLED] is False
    assert coordinator._quarter_refresh_pending is False
    coordinator._async_release.assert_awaited_once()


def test_solar_pid_is_bounded_by_planned_power_during_override():
    actuator = SimpleNamespace(async_apply=AsyncMock(return_value="power_updated"))
    received_limits = []

    def pid(plan, grid, battery, limits):
        received_limits.append(limits)
        return DispatchPlan("charge", limits[0], "closed_loop_pid_step")

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        settings={
            SET_CONTROL_ENABLED: True,
            SET_DIRECTION_DELAY: 60,
            SET_MIN_CONTROL_POWER: 0,
            SET_DISCHARGE_OFFSET: 0,
        },
        _manual_mode=None,
        _controlled_samples=0,
        _grid_samples=1,
        _control_status="enabled",
        _control_was_on=False,
        _pid_memory=None,
        sample_estimator=SimpleNamespace(interval_s=10),
        _planner_action=lambda *args: DispatchPlan("charge", 500, "pv_surplus_reduce_export"),
        _pid_command=pid,
        _get_actuator=lambda: actuator,
    )

    asyncio.run(
        NexusCoordinator._async_control(
            coordinator,
            {},
            (-1000.0, -1000.0, -1000.0),
            0.0,
            (5000.0, 5000.0),
        )
    )

    assert received_limits == [(500.0, 5000.0)]
    assert actuator.async_apply.await_args.args[:2] == ("charge", 500.0)


def test_planner_caps_pid_deadband_hold_even_if_battery_was_above_target():
    actuator = SimpleNamespace(async_apply=AsyncMock(return_value="power_updated"))
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        settings={
            SET_CONTROL_ENABLED: True,
            SET_DIRECTION_DELAY: 60,
            SET_MIN_CONTROL_POWER: 0,
            SET_DISCHARGE_OFFSET: 0,
        },
        _manual_mode=None,
        _controlled_samples=0,
        _grid_samples=1,
        _control_status="enabled",
        _control_was_on=False,
        _pid_memory=None,
        sample_estimator=SimpleNamespace(interval_s=10),
        _planner_action=lambda *args: DispatchPlan("charge", 500, "pv_surplus_reduce_export"),
        _pid_command=lambda *args: DispatchPlan("charge", 2000, "deadband_hold"),
        _get_actuator=lambda: actuator,
    )

    asyncio.run(
        NexusCoordinator._async_control(
            coordinator,
            {},
            (-1000.0, -1000.0, -1000.0),
            0.0,
            (5000.0, 5000.0),
        )
    )

    assert actuator.async_apply.await_args.args[:2] == ("charge", 500)


def test_diagnostic_planning_is_backgrounded_and_does_not_duplicate_work():
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
            _quarter_task=None,
            _quarter_last_start=None,
            _quarter_status="unavailable",
            hass=SimpleNamespace(async_create_task=asyncio.create_task),
        )

        async def run(data, now, limits):
            data["separate_snapshot"] = True
            started.set()
            await release.wait()
            coordinator._quarter_status = "experimental"

        coordinator._async_run_experimental_quarter_plan = run
        data = {"control_status": "unchanged"}
        now = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
        NexusCoordinator._schedule_experimental_quarter_plan(coordinator, data, now, (5000, 5000))
        task = coordinator._quarter_task
        await started.wait()
        assert not task.done()
        assert "separate_snapshot" not in data

        NexusCoordinator._schedule_experimental_quarter_plan(coordinator, data, now, (5000, 5000))
        assert coordinator._quarter_task is task
        release.set()
        await task
        NexusCoordinator._schedule_experimental_quarter_plan(coordinator, data, now, (5000, 5000))
        assert coordinator._quarter_task is task
        assert data["experimental_quarter_plan"] == "experimental"

    asyncio.run(scenario())


def test_diagnostic_planning_ticks_on_wall_clock_aligned_interval(monkeypatch):
    """§10.21: ticks are aligned to the wall clock every plan_interval_s, ticking
    PLAN_TICK_BEFORE_END_S (120 s) before each interval boundary — for the default
    900 s that is :13/:28/:43/:58, i.e. 2 min before the quarter ends."""
    clock = [1000.0]
    monkeypatch.setattr(coordinator_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def scenario():
        run = AsyncMock()
        coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
            settings={SET_PLAN_INTERVAL_S: 900},
            _quarter_task=None,
            _quarter_last_start=None,
            _quarter_status="unavailable",
            _async_run_experimental_quarter_plan=run,
            hass=SimpleNamespace(async_create_task=asyncio.create_task),
        )
        base = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
        NexusCoordinator._schedule_experimental_quarter_plan(coordinator, {}, base, (5000, 5000))
        await coordinator._quarter_task
        assert run.await_count == 1

        coordinator._quarter_status = "experimental"
        # Next aligned tick for interval 900 with a 120 s lead is 12:13.
        NexusCoordinator._schedule_experimental_quarter_plan(
            coordinator, {}, base + timedelta(minutes=12, seconds=59), (5000, 5000)
        )
        assert run.await_count == 1
        NexusCoordinator._schedule_experimental_quarter_plan(
            coordinator, {}, base + timedelta(minutes=13), (5000, 5000)
        )
        await coordinator._quarter_task
        assert run.await_count == 2

        # A pending refresh (input change) bypasses the alignment and runs at once.
        coordinator._quarter_refresh_pending = True
        NexusCoordinator._schedule_experimental_quarter_plan(
            coordinator, {}, base + timedelta(minutes=14), (5000, 5000)
        )
        await coordinator._quarter_task
        assert run.await_count == 3
        # The next regular tick is still the aligned 12:28.
        assert coordinator._quarter_next_tick == (base + timedelta(minutes=28)).timestamp()

    asyncio.run(scenario())


def test_plan_age_limit_follows_plan_interval_setting():
    """§10.21: the execution-time staleness gate is plan_interval_s + 60 (default 960 s)."""
    now = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    slot = {
        "start": now.isoformat(),
        "forecast_start": now.isoformat(),
        "duration_hours": 0.25,
        "price_eur_kwh": 0.50,
        "export_tax_eur_kwh": export_deduction(0.50, 0.11),
        "power_w": 5000.0,
        "discharge_mode": "export",
    }
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        experimental_quarter_plan={
            "generated_at": now.isoformat(),
            "minimum_earnings_eur_kwh": 0.15,
            "slots": [slot],
        },
        _quarter_status="experimental",
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: False,
            SET_TAX: 0.11,
        },
        sample_estimator=SimpleNamespace(interval_s=10),
        price_forecast=[(now, 0.50)],
        price_forecast_taxes={},
        _planner_measurement_ages=lambda moment: (1, 1, 1, 1, 1),
    )
    data = {CONF_BATTERY_SOC: 80.0, CONF_ELECTRICITY_PRICE: 0.50}

    def action(moment):
        return NexusCoordinator._planner_action(
            coordinator, data, moment, (100.0, 100.0, 100.0), 0.0, (3000.0, 3000.0)
        )

    assert action(now + timedelta(seconds=899)).mode == "discharge"
    assert action(now + timedelta(seconds=961)).mode == "idle"


def test_unavailable_startup_plan_retries_before_five_minutes(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(coordinator_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def scenario():
        run = AsyncMock()
        coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
            _quarter_task=None,
            _quarter_last_start=None,
            _quarter_status="unavailable",
            _async_run_experimental_quarter_plan=run,
            hass=SimpleNamespace(async_create_task=asyncio.create_task),
        )
        now = datetime(2026, 11, 12, 12, 0, tzinfo=UTC)
        NexusCoordinator._schedule_experimental_quarter_plan(coordinator, {}, now, (5000, 5000))
        await coordinator._quarter_task

        clock[0] += 29
        NexusCoordinator._schedule_experimental_quarter_plan(coordinator, {}, now, (5000, 5000))
        assert run.await_count == 1
        clock[0] += 1
        NexusCoordinator._schedule_experimental_quarter_plan(coordinator, {}, now, (5000, 5000))
        await coordinator._quarter_task
        assert run.await_count == 2

    asyncio.run(scenario())


def test_initial_planning_waits_for_restored_settings():
    async def scenario():
        run = AsyncMock()
        now = datetime(2026, 11, 12, 12, 0, tzinfo=UTC)
        coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
            settings={SET_CONTROL_ENABLED: False, SET_MIN_EARNINGS: 0.20},
            _planner_startup_ready=False,
            _quarter_refresh_pending=False,
            _quarter_task=None,
            _quarter_last_start=None,
            _quarter_status="unavailable",
            _async_run_experimental_quarter_plan=run,
            hass=SimpleNamespace(async_create_task=asyncio.create_task),
        )

        async def refresh():
            NexusCoordinator._schedule_experimental_quarter_plan(
                coordinator, {"earnings": coordinator.settings[SET_MIN_EARNINGS]}, now, (5000, 5000)
            )

        coordinator.async_refresh = refresh
        await refresh()
        assert coordinator._quarter_task is None
        NexusCoordinator.set_setting(coordinator, SET_MIN_EARNINGS, 0.12)
        await NexusCoordinator.async_start_planning(coordinator)
        await coordinator._quarter_task

        assert run.await_args.args[0]["earnings"] == 0.12
        assert coordinator.settings[SET_CONTROL_ENABLED] is False

    asyncio.run(scenario())


def test_integration_starts_planning_after_entity_setup(monkeypatch):
    events = []

    async def setup():
        events.append("coordinator_setup")

    async def first_refresh():
        events.append("first_refresh")

    async def forward(entry, platforms):
        events.append("restore_entities")

    async def start():
        events.append("start_planning")

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        async_setup=setup,
        async_config_entry_first_refresh=first_refresh,
        async_start_planning=start,
    )
    monkeypatch.setattr(integration_module, "NexusCoordinator", lambda hass, entry: coordinator)
    hass = SimpleNamespace(
        data={},
        config_entries=SimpleNamespace(async_forward_entry_setups=forward),
        http=SimpleNamespace(register_view=lambda view: None),
    )
    entry = SimpleNamespace(
        entry_id="test", async_on_unload=MagicMock(), add_update_listener=MagicMock()
    )

    assert asyncio.run(integration_module.async_setup_entry(hass, entry)) is True
    assert events == ["coordinator_setup", "first_refresh", "restore_entities", "start_planning"]


def test_startup_plan_recovers_after_forecast_becomes_available(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(coordinator_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def executor(function):
        return function()

    async def scenario():
        start = datetime(2026, 11, 12, 12, tzinfo=UTC)
        now = start + timedelta(minutes=5)
        coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
            price_forecast=[],
            price_forecast_taxes={},
            settings={
                SET_MIN_DISCHARGE_SOC: 10,
                SET_MIN_EARNINGS: 0.15,
                SET_EXPORT_INCLUDES_TAX: True,
            },
            tracker=SimpleNamespace(
                state=SimpleNamespace(stored_value=0.10)
            ),
            hass=SimpleNamespace(
                async_create_task=asyncio.create_task, async_add_executor_job=executor
            ),
            _experimental_solar_quarters=lambda moment, source="ml": {},
            _planner_solar_source=lambda: "ml",
            experimental_quarter_plan={},
            _quarter_task=None,
            _quarter_last_start=None,
            _quarter_status="unavailable",
        )
        coordinator._async_experimental_quarter_plan = lambda data, moment, limits: (
            NexusCoordinator._async_experimental_quarter_plan(coordinator, data, moment, limits)
        )
        coordinator._async_run_experimental_quarter_plan = lambda data, moment, limits: (
            NexusCoordinator._async_run_experimental_quarter_plan(coordinator, data, moment, limits)
        )
        data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.0}
        NexusCoordinator._schedule_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
        await coordinator._quarter_task
        assert coordinator._quarter_status == "unavailable"

        coordinator.price_forecast = [
            (start, 0.40),
            (start + timedelta(minutes=15), 0.20),
            (start + timedelta(minutes=30), 0.80),
        ]
        clock[0] += 30
        NexusCoordinator._schedule_experimental_quarter_plan(
            coordinator, data, now + timedelta(seconds=30), (10000, 10000)
        )
        await coordinator._quarter_task
        assert coordinator._quarter_status == "experimental"
        assert len(coordinator.experimental_quarter_plan["slots"]) == 3

    asyncio.run(scenario())


def test_earnings_change_during_planning_queues_latest_value():
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        rerun_started = asyncio.Event()
        calls = []
        now = datetime(2026, 11, 12, 20, 5, tzinfo=UTC)

        async def run(data, moment, limits):
            calls.append(data["earnings"])
            if len(calls) == 1:
                started.set()
                await release.wait()
            else:
                rerun_started.set()

        coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
            entry=SimpleNamespace(entry_id="test"),
            settings={SET_MIN_EARNINGS: 0.15},
            _quarter_task=None,
            _quarter_last_start=None,
            _quarter_status="experimental",
            _quarter_refresh_pending=False,
            _async_run_experimental_quarter_plan=run,
            hass=SimpleNamespace(async_create_task=asyncio.create_task),
        )

        async def refresh():
            NexusCoordinator._schedule_experimental_quarter_plan(
                coordinator, {"earnings": coordinator.settings[SET_MIN_EARNINGS]}, now, (5000, 5000)
            )

        coordinator.async_refresh = refresh
        coordinator.set_setting = lambda key, value: NexusCoordinator.set_setting(
            coordinator, key, value
        )
        description = next(setting for setting in SETTINGS if setting.key == SET_MIN_EARNINGS)
        entity = NexusSettingNumber(coordinator, description)
        entity.async_write_ha_state = lambda: None

        await refresh()
        first_task = coordinator._quarter_task
        await started.wait()
        await entity.async_set_native_value(0.12)
        await entity.async_set_native_value(0.16)
        assert coordinator._quarter_task is first_task
        assert calls == [0.15]
        release.set()
        await first_task
        await asyncio.wait_for(rerun_started.wait(), timeout=2)
        await coordinator._quarter_task
        assert calls == [0.15, 0.16]

    asyncio.run(scenario())


def test_diagnostic_background_failure_is_fail_closed():
    async def fail(data, now, limits):
        raise RuntimeError("forecast failure")

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        experimental_quarter_plan={"slots": ["stale"]},
        _quarter_status="experimental",
        _async_experimental_quarter_plan=fail,
    )
    asyncio.run(
        NexusCoordinator._async_run_experimental_quarter_plan(
            coordinator, {}, datetime(2026, 11, 9, tzinfo=UTC), (5000, 5000)
        )
    )

    assert coordinator.experimental_quarter_plan == {}
    assert coordinator._quarter_status == "unavailable"


def test_background_plan_immediately_publishes_its_status():
    async def calculate(data, now, limits):
        data["experimental_quarter_plan"] = "experimental"

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        experimental_quarter_plan={"slots": []},
        _quarter_status="unavailable",
        _async_experimental_quarter_plan=calculate,
        data={"experimental_quarter_plan": "unavailable", "control_status": "disabled"},
        async_set_updated_data=MagicMock(),
    )
    asyncio.run(
        NexusCoordinator._async_run_experimental_quarter_plan(
            coordinator, {}, datetime(2026, 11, 12, tzinfo=UTC), (5000, 5000)
        )
    )

    coordinator.async_set_updated_data.assert_called_once_with(
        {"experimental_quarter_plan": "experimental", "control_status": "disabled"}
    )


def test_background_plan_does_not_mask_failed_coordinator_refresh():
    async def calculate(data, now, limits):
        data["experimental_quarter_plan"] = "experimental"

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        experimental_quarter_plan={"slots": []},
        _quarter_status="unavailable",
        _async_experimental_quarter_plan=calculate,
        data={"experimental_quarter_plan": "unavailable"},
        last_update_success=False,
        async_set_updated_data=MagicMock(),
    )
    asyncio.run(
        NexusCoordinator._async_run_experimental_quarter_plan(
            coordinator, {}, datetime(2026, 11, 12, tzinfo=UTC), (5000, 5000)
        )
    )

    coordinator.async_set_updated_data.assert_not_called()


def test_diagnostic_keeps_previous_plan_while_recalculation_is_running():
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        old_plan = {"slots": ["old"]}
        coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
            experimental_quarter_plan=old_plan,
            _quarter_status="experimental",
        )

        async def recalculate(data, now, limits):
            started.set()
            await release.wait()
            coordinator.experimental_quarter_plan = {"slots": ["new"]}
            data["experimental_quarter_plan"] = "experimental"

        coordinator._async_experimental_quarter_plan = recalculate
        task = asyncio.create_task(
            NexusCoordinator._async_run_experimental_quarter_plan(
                coordinator, {}, datetime(2026, 11, 9, tzinfo=UTC), (5000, 5000)
            )
        )
        await started.wait()
        assert coordinator.experimental_quarter_plan == old_plan
        release.set()
        await task
        assert coordinator.experimental_quarter_plan == {"slots": ["new"]}

    asyncio.run(scenario())


def test_real_diagnostic_does_not_clear_valid_plan_before_executor_finishes():
    async def scenario():
        now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
        start = now.replace(minute=15)
        started = asyncio.Event()
        release = asyncio.Event()
        old_plan = {"slots": ["old"]}

        async def executor(function):
            started.set()
            await release.wait()
            return function()

        coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
            experimental_quarter_plan=old_plan,
            price_forecast=[(start, 0.20), (start + timedelta(minutes=15), 0.70)],
            price_forecast_taxes={},
            settings={
                SET_MIN_DISCHARGE_SOC: 10,
                SET_MIN_EARNINGS: 0.15,
                SET_EXPORT_INCLUDES_TAX: True,
            },
            tracker=SimpleNamespace(
                state=SimpleNamespace(stored_value=0.30)
            ),
            hass=SimpleNamespace(async_add_executor_job=executor),
            _experimental_solar_quarters=lambda now, source="ml": {},
            _planner_solar_source=lambda: "ml",
        )
        data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.11}
        task = asyncio.create_task(
            NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (5000, 5000))
        )
        await started.wait()
        try:
            assert coordinator.experimental_quarter_plan == old_plan
        finally:
            release.set()
            await task

    asyncio.run(scenario())


def test_diagnostic_only_uses_complete_solar_forecast():
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    start = now.replace(minute=15)
    second = start + timedelta(minutes=15)

    async def executor(function):
        return function()

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[(start, 0.20), (second, 0.70)],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: False,
            "tax_per_kwh": 0.11,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=1.0)),
        # Known house demand so the planner can turn solar surplus into charging
        # (§10.36 charges from solar first); without it the surplus is unusable and
        # the complete/incomplete plans would tie.
        demand_details={
            "slots": [
                {"start": start.isoformat(), "total_w": 500.0},
                {"start": second.isoformat(), "total_w": 500.0},
            ]
        },
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda now, source="ml": {start: 1.25, second: 0.0},
        _planner_solar_source=lambda: "ml",
    )
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.11}
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (5000, 5000))
    )
    complete = coordinator.experimental_quarter_plan

    coordinator._experimental_solar_quarters = lambda now, source="ml": {start: 1.25}
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (5000, 5000))
    )
    incomplete = coordinator.experimental_quarter_plan

    assert complete["solar_included"] is True
    assert incomplete["solar_included"] is False
    # With the complete forecast the 1.25 kWh surplus covers part of the charge,
    # so the plan is less loss-making than the all-grid incomplete plan.
    assert complete["estimated_profit_eur"] > incomplete["estimated_profit_eur"]
    assert complete["slots"][1]["solar_forecast_kwh"] == pytest.approx(0.0)
    assert incomplete["slots"][1]["solar_forecast_kwh"] is None


def test_diagnostic_scales_current_quarter_solar_to_remaining_time():
    now = datetime(2026, 11, 9, 12, 7, 30, tzinfo=UTC)
    start = now.replace(minute=0, second=0)
    second = start + timedelta(minutes=15)

    async def executor(function):
        return function()

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[(start, 0.20), (second, 0.70)],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=1.0)),
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda now, source="ml": {start: 1.0, second: 0.0},
        _planner_solar_source=lambda: "ml",
    )
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.11}

    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (5000, 5000))
    )

    first = coordinator.experimental_quarter_plan["slots"][0]
    assert first["start"] == now.isoformat()
    assert first["forecast_start"] == start.isoformat()
    assert first["duration_hours"] == pytest.approx(0.125)
    assert first["solar_forecast_kwh"] == pytest.approx(0.5)


def test_solar_diagnostic_reads_selected_local_today_and_tomorrow():
    now = datetime(2026, 11, 9, 18, 30, tzinfo=UTC)
    entities = {
        CONF_SOLAR_HOURLY_TODAY: "sensor.selected_today",
        CONF_SOLAR_HOURLY_TOMORROW: "sensor.selected_tomorrow",
    }
    states = {
        "sensor.selected_today": SimpleNamespace(
            state="10.91",
            attributes={"unit_of_measurement": "kWh", "hourly_forecast": {"20:00": 0.4}},
        ),
        "sensor.selected_tomorrow": SimpleNamespace(
            state="4.24", attributes={"unit_of_measurement": "kWh", "hours": {"08:00": 0.102}}
        ),
    }
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="Europe/Amsterdam"), states=states),
        configured_entity_id=entities.get,
    )

    quarters = NexusCoordinator._experimental_solar_quarters(coordinator, now)

    assert quarters[datetime(2026, 11, 9, 19, tzinfo=UTC)] == pytest.approx(0.1)
    assert quarters[datetime(2026, 11, 10, 7, tzinfo=UTC)] == pytest.approx(0.102 / 4)
    assert len(quarters) == 8


def test_second_cycle_only_when_it_is_profitable():
    settings = {
        "capacity_kwh": 20.0,
        "initial_soc_pct": 0.0,
        "min_soc_pct": 0.0,
        "max_power_w": 10_000.0,
        "efficiency": 1.0,
        "min_profit_eur_per_kwh": 0.15,
        "export_tax_eur_per_kwh": 0.0,
    }
    two = plan_quarters([price for price in (0.40, 0.60, 0.55, 0.80) for _ in range(8)], **settings)
    one = plan_quarters([price for price in (0.40, 0.60, 0.55, 0.65) for _ in range(8)], **settings)

    assert two.profit_eur == pytest.approx(9.0)
    assert one.profit_eur == pytest.approx(5.0)
    assert all(power == 0 for power in one.power_w[8:24])


def test_nom_charge_gate_blocks_solar_charge_at_or_below_threshold():
    base = dict(
        capacity_kwh=2.5,
        initial_soc_pct=50.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.0,
        export_tax_eur_per_kwh=0.11,
        solar_kwh=[1.0, 0.0],
    )
    # Surplus slot0 = 4000 - 1000 = 3000 W > 200 W -> solar charge in slot 0.
    allowed = plan_quarters(
        [0.5, 0.55], house_forecast_w=[1000.0, 0.0], nom_charge_min_surplus_w=200.0, **base
    )
    assert allowed.charge_source[0] == "solar"
    assert allowed.power_w[0] < 0
    assert allowed.power_w[1] > 0
    # Surplus 100 W <= 200 W threshold -> gated: no solar charge.
    gated = plan_quarters(
        [0.5, 0.55], house_forecast_w=[3900.0, 0.0], nom_charge_min_surplus_w=200.0, **base
    )
    assert gated.charge_source[0] != "solar"
    # Boundary is strict: surplus == threshold is gated too.
    boundary = plan_quarters(
        [0.5, 0.55], house_forecast_w=[3800.0, 0.0], nom_charge_min_surplus_w=200.0, **base
    )
    assert boundary.charge_source[0] != "solar"
    # Missing house prediction for the slot -> gated even with high solar.
    missing = plan_quarters(
        [0.5, 0.55], house_forecast_w=[None, 0.0], nom_charge_min_surplus_w=200.0, **base
    )
    assert missing.charge_source[0] != "solar"


def test_nom_discharge_gate_blocks_sale_at_or_below_min_demand():
    base = dict(
        capacity_kwh=20.0,
        initial_soc_pct=25.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.05,
        export_tax_eur_per_kwh=0.11,
        export_reserve_soc_pct=30.0,
        # §10.16 floor = 0.42 + 0.05 = 0.47: above the taxed export price (0.39) so
        # below the reserve only the NOM gate applies, while the NOM sale (0.5)
        # still clears the margin against the stored value.
        initial_value_eur_per_kwh=0.42,
    )
    # Demand 3000 W > 200 W -> NOM discharge capped at 3000 W per slot.
    allowed = plan_quarters(
        [0.5] * 4, house_forecast_w=[3000.0] * 4, nom_discharge_min_demand_w=200.0, **base
    )
    assert allowed.power_w == pytest.approx((3000.0,) * 4)
    # Predicted demand 150 W <= 200 W threshold -> no NOM discharge at all.
    gated = plan_quarters(
        [0.5] * 4, house_forecast_w=[150.0] * 4, nom_discharge_min_demand_w=200.0, **base
    )
    assert gated.power_w == (0.0,) * 4
    # Boundary is strict: demand == threshold is gated.
    boundary = plan_quarters(
        [0.5] * 4, house_forecast_w=[200.0] * 4, nom_discharge_min_demand_w=200.0, **base
    )
    assert boundary.power_w == (0.0,) * 4
    # Missing demand prediction -> no NOM discharge.
    missing = plan_quarters(
        [0.5] * 4, house_forecast_w=[None] * 4, nom_discharge_min_demand_w=200.0, **base
    )
    assert missing.power_w == (0.0,) * 4


def test_plan_slots_carry_forecast_demand_surplus_and_effective_thresholds():
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    start = now.replace(minute=15)
    second = start + timedelta(minutes=15)

    async def executor(function):
        return function()

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[(start, 0.20), (second, 0.70)],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
            SET_MIN_CONTROL_POWER: 200,
            SET_NOM_CHARGE_MIN_SURPLUS_W: 0,
            SET_NOM_DISCHARGE_MIN_DEMAND_W: 0,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.30)),
        demand_details={
            "slots": [
                {"start": start.isoformat(), "total_w": 1500.0},
                {"start": second.isoformat(), "total_w": 800.0},
            ]
        },
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda now, source="ml": {start: 0.5, second: 0.0},
        _planner_solar_source=lambda: "ml",
    )
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.11}
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (5000, 5000))
    )

    plan = coordinator.experimental_quarter_plan
    # Effective thresholds are max(setting, min_control_power_w).
    assert plan["nom_charge_min_surplus_w"] == 200
    assert plan["nom_discharge_min_demand_w"] == 200
    assert plan["solar_source"] == "ml"
    slot0, slot1 = plan["slots"]
    assert slot0["demand_forecast_w"] == 1500.0
    assert slot0["solar_forecast_kwh"] == pytest.approx(0.5)
    # 0.5 kWh in a quarter = 2000 W; surplus = 2000 - 1500 = 500 W.
    assert slot0["surplus_forecast_w"] == pytest.approx(500.0)
    assert slot1["demand_forecast_w"] == 800.0
    assert slot1["surplus_forecast_w"] == pytest.approx(-800.0)
    # NOM annotation uses the per-slot predicted demand and the threshold.
    expected_mode = (
        "nom" if 0 < slot1["power_w"] <= 800.0 and 800.0 > 200 else "export"
        if slot1["power_w"] > 0
        else "none"
    )
    assert slot1["discharge_mode"] == expected_mode


def test_slot_action_maps_the_five_planner_actions():
    assert slot_action(0.0, "none", "none") == "idle"
    assert slot_action(2500.0, "none", "export") == "discharge"
    assert slot_action(2500.0, "none", "nom") == "nom_discharge"
    assert slot_action(-3000.0, "grid", "none") == "charge"
    assert slot_action(-3000.0, "solar", "none") == "nom_charge"


def test_plan_slots_carry_the_action_field():
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    start = now.replace(minute=15)
    second = start + timedelta(minutes=15)

    async def executor(function):
        return function()

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[(start, 0.20), (second, 0.70)],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
            SET_MIN_CONTROL_POWER: 200,
            SET_NOM_CHARGE_MIN_SURPLUS_W: 0,
            SET_NOM_DISCHARGE_MIN_DEMAND_W: 0,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.30)),
        demand_details={
            "slots": [
                {"start": start.isoformat(), "total_w": 10_000.0},
                {"start": second.isoformat(), "total_w": 10_000.0},
            ]
        },
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda now, source="ml": {},
        _planner_solar_source=lambda: "none",
    )
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.11}
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (5000, 5000))
    )
    slots = coordinator.experimental_quarter_plan["slots"]
    assert slots[0]["power_w"] < 0
    assert slots[0]["action"] == "charge"
    assert slots[1]["power_w"] > 0
    # High predicted demand (10 kW) -> NOM discharge.
    assert slots[1]["action"] == "nom_discharge"
    assert slots[1]["discharge_mode"] == "nom"


def test_peak_full_cheap_charge_feeds_morning_and_evening_peaks():
    """§10.6: one full charge at the cheapest hours feeds two discharge peaks."""
    prices = [0.02] * 8 + [0.45, 0.45] + [0.20] * 6 + [0.55] * 4 + [0.20] * 4
    result = plan_quarters(
        prices,
        capacity_kwh=10.0,
        initial_soc_pct=10.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.10,
        export_tax_eur_per_kwh=0.0,
        export_reserve_soc_pct=10.0,
    )

    assert result.strategy == "peak"
    # Charge (nearly) fully at the cheap night slots 0-4.
    assert all(power < 0 for power in result.power_w[:5])
    assert result.power_w[5:8] == (0.0, 0.0, 0.0)
    assert max(result.soc_pct[:8]) == pytest.approx(100.0)
    # Partial discharge at the morning peak, top-up at midday, full discharge
    # at the evening peak: one charge block feeds two discharge blocks.
    assert result.power_w[8] > 0 and result.power_w[9] > 0
    assert any(power < 0 for power in result.power_w[10:16])
    assert all(power > 0 for power in result.power_w[16:20])
    assert all(10 - 1e-7 <= soc <= 100 + 1e-7 for soc in result.soc_pct)
    assert result.profit_eur == pytest.approx(5.8031, abs=1e-3)


def test_peak_peak_fed_from_multiple_charge_blocks():
    """§10.6: the cheapest block alone cannot fill the peak -> a second block."""
    prices = [0.05, 0.05] + [0.25] * 8 + [0.50] * 2
    result = plan_quarters(
        prices,
        capacity_kwh=10.0,
        initial_soc_pct=10.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.10,
        export_tax_eur_per_kwh=0.0,
        export_reserve_soc_pct=10.0,
    )

    assert result.strategy == "peak"
    assert result.power_w[0] == pytest.approx(-10_000.0)
    assert result.power_w[1] == pytest.approx(-10_000.0)
    # The remaining energy comes from a second, pricier charge block.
    assert result.power_w[2] < 0
    assert result.power_w[10] > 0 and result.power_w[11] > 0
    assert all(10 - 1e-7 <= soc <= 100 + 1e-7 for soc in result.soc_pct)
    assert result.profit_eur == pytest.approx(2.1715, abs=1e-3)


def test_peak_skips_unprofitable_peak():
    result = plan_quarters(
        [0.25, 0.30],
        capacity_kwh=10.0,
        initial_soc_pct=10.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.10,
        export_tax_eur_per_kwh=0.0,
    )

    assert all(power == 0 for power in result.power_w)
    assert result.profit_eur == 0.0


def test_peak_respects_nom_sale_cap_below_export_reserve():
    arguments = {
        "capacity_kwh": 10.0,
        "min_soc_pct": 10.0,
        "max_power_w": 10_000.0,
        "efficiency": 1.0,
        "min_profit_eur_per_kwh": 0.10,
        "export_tax_eur_per_kwh": 0.0,
        "house_load_w": 1000.0,
        "export_reserve_soc_pct": 30.0,
        # Floor 0.7 stays above the 0.5 sale price: below the reserve only NOM applies.
        "initial_value_eur_per_kwh": 0.6,
    }
    below = plan_quarters([0.10, 0.50], initial_soc_pct=10.0, **arguments)
    assert below.power_w[1] == pytest.approx(1000.0)  # NOM cap, not 10 kW
    above = plan_quarters([0.10, 0.50], initial_soc_pct=50.0, **arguments)
    assert above.power_w[1] == pytest.approx(10_000.0)  # above reserve: full export


def test_peak_sources_from_solar_surplus_first():
    """§10.6: solar surplus (valued at price − tax) is the cheapest source."""
    result = plan_quarters(
        [0.30, 0.25, 0.60],
        capacity_kwh=10.0,
        initial_soc_pct=10.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.10,
        export_tax_eur_per_kwh=0.11,
        house_load_w=0.0,
        export_reserve_soc_pct=10.0,
        solar_kwh=[1.0, 0.0, 0.0],
    )

    assert result.strategy == "peak"
    assert result.charge_source == ("solar", "grid", "none")
    assert result.power_w[0] == pytest.approx(-4_000.0)  # 1.0 kWh surplus
    assert result.power_w[1] == pytest.approx(-6_000.0)  # grid top-up
    assert result.power_w[2] == pytest.approx(10_000.0)
    assert result.profit_eur == pytest.approx(0.66, abs=1e-6)


def test_dp_strategy_kept_when_peak_is_not_better():
    result = plan_quarters(
        [0.40, 0.60, 0.55, 0.65],
        capacity_kwh=2.5,
        initial_soc_pct=0.0,
        min_soc_pct=0.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
    )

    assert result.strategy == "dp"
    assert result.power_w == pytest.approx((-10_000, 0, 0, 10_000))
    assert result.profit_eur == pytest.approx(0.625)


def test_terminal_charge_and_discharge_slots_run_at_max_power():
    """§10.7: a block ending at 100 % (charge) or min SOC (discharge) ends at 10 kW."""
    result = plan_quarters(
        [0.05] * 8 + [0.50] * 4,
        capacity_kwh=10.0,
        initial_soc_pct=10.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.10,
        export_tax_eur_per_kwh=0.0,
        export_reserve_soc_pct=10.0,
    )

    charge_indices = [i for i, p in enumerate(result.power_w) if p < 0]
    discharge_indices = [i for i, p in enumerate(result.power_w) if p > 0]
    # Last slot of the charge block (ends at 100 %) and of the discharge block
    # (ends at min SOC) run at max power.
    assert result.power_w[charge_indices[-1]] == pytest.approx(-10_000.0)
    assert result.power_w[discharge_indices[-1]] == pytest.approx(10_000.0)
    # §10.23: the boost is not energy-preserving — earlier slots keep their power and
    # the terminal slot is max, so commanded block energy exceeds the goal energy;
    # the SOC series clamps at the goals and profit is computed pre-boost.
    assert sum(-p for p in result.power_w if p < 0) * 0.25 / 1000 > 9.0
    assert max(result.soc_pct) == pytest.approx(100.0)
    assert min(result.soc_pct) == pytest.approx(10.0)
    assert result.profit_eur == pytest.approx(4.05)


def test_terminal_discharge_below_reserve_stays_nom_capped():
    """§10.7: below the export reserve the boost is capped at house − solar."""
    result = plan_quarters(
        [0.10, 0.50],
        capacity_kwh=10.0,
        initial_soc_pct=10.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.10,
        export_tax_eur_per_kwh=0.0,
        house_load_w=1000.0,
        export_reserve_soc_pct=30.0,
        # Floor 0.7 stays above the 0.5 sale price: below the reserve only NOM applies.
        initial_value_eur_per_kwh=0.6,
    )

    assert result.power_w[1] == pytest.approx(1000.0)  # NOM gate, not 10 kW


def test_non_terminal_blocks_are_not_boosted():
    """§10.7: a block that does not reach its SOC target keeps its planned power."""
    result = plan_quarters(
        [0.20, 0.80, 0.20],
        capacity_kwh=20.0,
        initial_soc_pct=100.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.15,
        export_tax_eur_per_kwh=0.0,
        initial_value_eur_per_kwh=0.30,
    )

    # Single discharge slot ends at 87.5 % (not min SOC) -> unchanged.
    assert result.power_w == pytest.approx((0, 10_000, 0))
    assert result.soc_pct[-1] == pytest.approx(87.5)


def test_goal_charge_block_runs_whole_block_at_max_power():
    """§10.26: a grid charge block ending at 100 % runs at max power for every
    slot of the block (not only the terminal one), and the SOC series clamps at
    100 %; the idle stretch after the block stays idle."""
    result = plan_quarters(
        [0.05] * 8 + [0.50] * 4,
        capacity_kwh=10.0,
        initial_soc_pct=10.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.10,
        export_tax_eur_per_kwh=0.0,
    )

    charge_indices = [i for i, p in enumerate(result.power_w) if p < 0]
    assert charge_indices == [0, 1, 2, 3]
    assert all(result.power_w[i] == pytest.approx(-10_000.0) for i in charge_indices)
    assert all(result.power_w[i] == 0.0 for i in range(4, 8))
    assert max(result.soc_pct) == pytest.approx(100.0)
    assert result.soc_pct[3] == pytest.approx(100.0)


def test_frontload_tiebreak_prefers_earliest_shortest_charge_block():
    """§10.26: with equal prices the charge block is placed at the earliest
    slots and kept as short as possible (highest power), leaving the later part
    of the cheap window free as top-up buffer."""
    result = plan_quarters(
        [0.40] * 16 + [0.90] * 4,
        capacity_kwh=10.0,
        initial_soc_pct=10.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.08,
        export_tax_eur_per_kwh=0.0,
    )

    charge_indices = [i for i, p in enumerate(result.power_w) if p < 0]
    # 9 kWh to fill, the 4 peak slots absorb 10 kWh -> 4 charge slots are enough.
    assert charge_indices == [0, 1, 2, 3]
    assert all(result.power_w[i] == pytest.approx(-10_000.0) for i in charge_indices)
    assert all(result.power_w[i] == 0.0 for i in range(4, 16))


def test_frontload_tiebreak_does_not_override_real_price_difference():
    """§10.26: the front-load bonus only breaks ties; a genuinely cheaper later
    window still wins over an earlier expensive one."""
    result = plan_quarters(
        [0.10] * 4 + [0.05] * 4 + [0.50] * 4,
        capacity_kwh=10.0,
        initial_soc_pct=10.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.08,
        export_tax_eur_per_kwh=0.0,
    )

    charge_indices = [i for i, p in enumerate(result.power_w) if p < 0]
    assert charge_indices, "expected a charge block"
    assert min(charge_indices) >= 4  # cheap window at slots 4..7, not the front


def test_frontload_accepts_up_to_one_cent_loss_for_earlier_charging():
    """§10.28: a later window that is only 0.3 cent/kWh cheaper is NOT worth it —
    the planner charges the earliest slots at max power (accepted loss <= 1 cent)."""
    result = plan_quarters(
        [0.30] * 4 + [0.297] * 4 + [0.90] * 4,
        capacity_kwh=10.0,
        initial_soc_pct=10.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.08,
        export_tax_eur_per_kwh=0.0,
    )

    charge_indices = [i for i, p in enumerate(result.power_w) if p < 0]
    # Charging starts at the earliest slot at max power (old behavior picked the
    # later 0.297 window); within the 1-cent willingness a slightly cheaper later
    # slot may still fill the tail, but never displaces the early block.
    assert charge_indices[0] == 0
    assert result.power_w[0] == pytest.approx(-10_000.0)
    assert not all(i >= 4 for i in charge_indices)


def test_frontload_rejects_more_than_one_cent_loss():
    """§10.28: a later window that is 2 cents/kWh cheaper still wins — the
    willingness to pay for earliness is capped at 1 cent/kWh."""
    result = plan_quarters(
        [0.30] * 4 + [0.28] * 4 + [0.90] * 4,
        capacity_kwh=10.0,
        initial_soc_pct=10.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.08,
        export_tax_eur_per_kwh=0.0,
    )

    charge_indices = [i for i, p in enumerate(result.power_w) if p < 0]
    assert charge_indices, "expected a charge block"
    assert min(charge_indices) >= 4


def test_peak_planner_frontloads_within_one_cent():
    """§10.28: the peak-first search also sources from the earliest slots when the
    later slots are at most 1 cent/kWh cheaper (0.399 vs 0.40)."""
    result = plan_quarters(
        [0.40] * 4 + [0.399] * 4 + [0.90] * 4,
        capacity_kwh=10.0,
        initial_soc_pct=10.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.08,
        export_tax_eur_per_kwh=0.0,
    )

    charge_indices = [i for i, p in enumerate(result.power_w) if p < 0]
    assert charge_indices == [0, 1, 2, 3]
    assert all(result.power_w[i] == pytest.approx(-10_000.0) for i in charge_indices)


def test_peak_planner_takes_later_window_beyond_one_cent():
    """§10.28: later slots 2 cents/kWh cheaper are still preferred (0.38 vs 0.40)."""
    result = plan_quarters(
        [0.40] * 4 + [0.38] * 4 + [0.90] * 2,
        capacity_kwh=10.0,
        initial_soc_pct=10.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.08,
        export_tax_eur_per_kwh=0.0,
    )

    charge_indices = [i for i, p in enumerate(result.power_w) if p < 0]
    assert charge_indices, "expected a charge block"
    assert min(charge_indices) >= 4


def test_plan_prices_use_per_slot_demand_forecast_not_the_constant_fallback():
    """§10.8: prices follow house_forecast_w; house_load_w only fills unknown slots."""
    base = dict(
        capacity_kwh=20.0,
        initial_soc_pct=100.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.0,
        export_tax_eur_per_kwh=0.11,
        initial_value_eur_per_kwh=0.0,
        export_reserve_soc_pct=None,
    )
    no_house = plan_quarters([0.1, 0.5], house_forecast_w=[0.0, 0.0], **base)
    high_house = plan_quarters([0.1, 0.5], house_forecast_w=[8000.0, 8000.0], **base)
    # With no house load all discharge is exported (full tax); with 8 kW house load
    # only 20 % is exported, so the same sale earns more.
    assert high_house.profit_eur > no_house.profit_eur
    # The constant fallback only fills slots whose prediction is unknown.
    unknown = plan_quarters([0.1, 0.5], house_forecast_w=[None, None], house_load_w=8000.0, **base)
    assert unknown.profit_eur == pytest.approx(high_house.profit_eur)
    # An unknown slot with fallback 0 is fully exported (conservative).
    unknown_zero = plan_quarters([0.1, 0.5], house_forecast_w=[None, None], **base)
    assert unknown_zero.profit_eur == pytest.approx(no_house.profit_eur)


def test_active_slot_nom_cap_uses_predicted_demand_now_and_metadata_drops_house_load_w():
    """§10.8: the in-progress quarter is capped by house_forecast_w[0]; no constant in metadata."""
    start = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    now = start + timedelta(minutes=5)

    async def executor(function):
        return function()

    existing = {
        "minimum_earnings_eur_kwh": 0.15,
        "slots": [{
            "forecast_start": start.isoformat(),
            "price_eur_kwh": 0.80,
            "export_tax_eur_kwh": 0.0,
            "power_w": 6000.0,
            "charge_source": "none",
            "discharge_mode": "nom",
        }],
    }
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[
            (start, 0.80),
            (start + timedelta(minutes=15), 0.10),
            (start + timedelta(minutes=30), 0.80),
        ],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
            SET_TAX: 0.11,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.10)),
        demand_details={"slots": [
            {"start": start.isoformat(), "total_w": 1000.0},
            {"start": (start + timedelta(minutes=15)).isoformat(), "total_w": 0.0},
            {"start": (start + timedelta(minutes=30)).isoformat(), "total_w": 0.0},
        ]},
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
        experimental_quarter_plan=existing,
    )
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.0}
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    plan = coordinator.experimental_quarter_plan
    assert "house_load_w" not in plan
    active = plan["slots"][0]
    # The committed power is kept, but the projected SOC uses the NOM cap at the
    # predicted demand now (1000 W, no solar), not a constant average.
    assert active["power_w"] == 6000.0
    expected_soc = 50.0 - 1000 * (10 / 60) / 1000 / 0.97 / 20.8 * 100
    assert active["soc_pct"] == pytest.approx(expected_soc, abs=0.01)
    assert active["demand_forecast_w"] == 1000.0


def test_export_tax_switch_replans_instead_of_staying_unavailable():
    """Regression: toggling 'export incl. tax' mid-horizon must not wedge the planner.

    The previous plan's slots (and the quarter commitment) carry the old tax quote,
    so a quote-mismatch used to make every replan bail out with 'unavailable' until
    the switch was toggled back. Now the stale commitment is dropped and a fresh plan
    is published immediately, also after the quarter rolls over.
    """
    start = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    now = start + timedelta(minutes=5)

    async def executor(function):
        return function()

    forecast = [
        (start, 0.80),
        (start + timedelta(minutes=15), 0.20),
        (start + timedelta(minutes=30), 0.90),
    ]
    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=list(forecast),
        price_forecast_taxes={s: 0.11 for s, _ in forecast},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
            SET_TAX: 0.11,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.30)),
        demand_details={
            "slots": [{"start": s.isoformat(), "total_w": 1500.0} for s, _ in forecast]
        },
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
        experimental_quarter_plan={},
        _quarter_commitment=None,
    )
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.11}

    # Plan generated with export tax included (all slot taxes quoted as 0).
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    assert data["experimental_quarter_plan"] == "experimental"
    assert coordinator.experimental_quarter_plan["export_tax_eur_kwh"] == 0.0
    slots = coordinator.experimental_quarter_plan["slots"]
    assert all(s["export_tax_eur_kwh"] == 0.0 for s in slots)

    # Switch to 2027 mode (export tax no longer included): taxes become 0.11 per slot.
    coordinator.settings[SET_EXPORT_INCLUDES_TAX] = False
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    assert data["experimental_quarter_plan"] == "experimental"
    assert coordinator.experimental_quarter_plan["export_tax_eur_kwh"] == pytest.approx(
        export_deduction(0.80, 0.11)
    )
    assert [
        s["export_tax_eur_kwh"] for s in coordinator.experimental_quarter_plan["slots"]
    ] == [pytest.approx(export_deduction(price, 0.11)) for _, price in forecast]

    # Quarter rolls over: the previous plan's slots still carry the old tax quote,
    # but the planner must still regenerate (this used to stay 'unavailable').
    rollover = start + timedelta(minutes=15)
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(
            coordinator, data, rollover, (10000, 10000)
        )
    )
    assert data["experimental_quarter_plan"] == "experimental"
    assert coordinator.experimental_quarter_plan["slots"][0]["export_tax_eur_kwh"] == pytest.approx(
        export_deduction(0.20, 0.11)
    )


def _freeze_coordinator(start, forecast, previous_slots, freeze, min_earnings=0.15,
                        prev_earnings=0.15, with_key=True):
    async def executor(function):
        return function()

    settings = {
        SET_MIN_DISCHARGE_SOC: 10,
        SET_MIN_EARNINGS: min_earnings,
        SET_EXPORT_INCLUDES_TAX: True,
        SET_TAX: 0.11,
    }
    if with_key:
        settings[SET_PLAN_FREEZE_QUARTERS] = freeze
    return SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=list(forecast),
        price_forecast_taxes={s: 0.0 for s, _ in forecast},
        settings=settings,
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.30)),
        demand_details={
            "slots": [{"start": s.isoformat(), "total_w": 1500.0} for s, _ in forecast]
        },
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
        experimental_quarter_plan={
            "minimum_earnings_eur_kwh": prev_earnings,
            "slots": previous_slots,
        },
        _quarter_commitment=None,
    )


def _freeze_fixture(freeze, **kwargs):
    start = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    now = start + timedelta(minutes=5)
    forecast = [
        (start, 0.80),
        (start + timedelta(minutes=15), 0.20),
        (start + timedelta(minutes=30), 0.90),
        (start + timedelta(minutes=45), 0.85),
        (start + timedelta(minutes=60), 0.25),
    ]
    previous = [
        {
            "forecast_start": s.isoformat(),
            "price_eur_kwh": p,
            "export_tax_eur_kwh": 0.0,
            "power_w": power,
            "charge_source": "none",
            "discharge_mode": "export",
        }
        for (s, p), power in zip(
            forecast, (8000.0, 7000.0, 6000.0, 5000.0, 4321.0), strict=True
        )
    ]
    coordinator = _freeze_coordinator(start, forecast, previous, freeze, **kwargs)
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.0}
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    return coordinator, data, forecast


def test_freeze_window_keeps_non_nom_slots_of_previous_plan():
    """§10.15: the next N quarters keep the previous non-NOM actions, not replanned."""
    coordinator, data, _ = _freeze_fixture(freeze=4)
    assert data["experimental_quarter_plan"] == "experimental"
    plan = coordinator.experimental_quarter_plan
    assert plan["plan_freeze_quarters"] == 4
    slots = plan["slots"]
    assert len(slots) == 5
    # First four quarters are frozen from the previous plan (quotes still match).
    assert [s["power_w"] for s in slots[:4]] == [8000.0, 7000.0, 6000.0, 5000.0]
    assert all(s["discharge_mode"] == "export" for s in slots[:4])
    # The quarter beyond the freeze window is replanned (no longer the old 4321).
    assert slots[4]["power_w"] != 4321.0
    # The running quarter stays committed.
    assert coordinator._quarter_commitment is not None
    assert coordinator._quarter_commitment["power_w"] == 8000.0


def test_freeze_window_stops_at_nom_slot_beyond_running_quarter():
    coordinator, data, _ = _freeze_fixture(freeze=4)
    # Make the second previous slot NOM: the frozen prefix must stop there.
    start = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    now = start + timedelta(minutes=5)
    forecast = [
        (start, 0.80),
        (start + timedelta(minutes=15), 0.20),
        (start + timedelta(minutes=30), 0.90),
    ]
    previous = [
        {
            "forecast_start": s.isoformat(),
            "price_eur_kwh": p,
            "export_tax_eur_kwh": 0.0,
            "power_w": power,
            "charge_source": "none",
            "discharge_mode": mode,
        }
        for (s, p), power, mode in zip(
            forecast, (8000.0, 7000.0, 6000.0), ("export", "nom", "export"), strict=True
        )
    ]
    coordinator = _freeze_coordinator(start, forecast, previous, 4)
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.0}
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    slots = coordinator.experimental_quarter_plan["slots"]
    assert slots[0]["power_w"] == 8000.0  # running quarter still committed
    assert slots[1]["power_w"] != 7000.0  # NOM slot replanned


def test_freeze_dropped_on_quote_mismatch():
    """§10.9 generalized: a changed price quote ends the frozen prefix at that slot."""
    start = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    now = start + timedelta(minutes=5)
    forecast = [
        (start, 0.80),
        (start + timedelta(minutes=15), 0.20),
        (start + timedelta(minutes=30), 0.90),
    ]
    previous = [
        {
            "forecast_start": s.isoformat(),
            "price_eur_kwh": quote,
            "export_tax_eur_kwh": 0.0,
            "power_w": power,
            "charge_source": "none",
            "discharge_mode": "export",
        }
        # Second slot carries a stale quote (0.25 instead of 0.20).
        for (s, p), power, quote in zip(
            forecast, (8000.0, 7000.0, 6000.0), (0.80, 0.25, 0.90), strict=True
        )
    ]
    coordinator = _freeze_coordinator(start, forecast, previous, 3)
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.0}
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    assert data["experimental_quarter_plan"] == "experimental"
    slots = coordinator.experimental_quarter_plan["slots"]
    assert slots[0]["power_w"] == 8000.0  # quote matches: frozen
    assert slots[1]["power_w"] != 7000.0  # stale quote: replanned
    assert slots[1]["price_eur_kwh"] == 0.20


def test_freeze_zero_or_missing_means_only_running_quarter():
    for kwargs in ({"freeze": 0}, {"freeze": 4, "with_key": False}):
        coordinator, data, _ = _freeze_fixture(**kwargs)
        plan = coordinator.experimental_quarter_plan
        assert plan["plan_freeze_quarters"] == 1
        slots = plan["slots"]
        assert slots[0]["power_w"] == 8000.0  # running quarter committed
        assert slots[1]["power_w"] != 7000.0  # everything else replanned


def test_freeze_reduced_to_running_quarter_when_min_earnings_changed():
    coordinator, data, _ = _freeze_fixture(freeze=4, min_earnings=0.12, prev_earnings=0.15)
    plan = coordinator.experimental_quarter_plan
    assert plan["plan_freeze_quarters"] == 1
    slots = plan["slots"]
    assert slots[0]["power_w"] == 8000.0
    assert slots[1]["power_w"] != 7000.0


def _freeze_with_slot_powers(freeze, powers_modes):
    """Build a previous plan with the given (power_w, charge_source, discharge_mode)
    per forecast quarter and run one planning tick."""
    start = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    now = start + timedelta(minutes=5)
    forecast = [
        (start, 0.80),
        (start + timedelta(minutes=15), 0.20),
        (start + timedelta(minutes=30), 0.90),
        (start + timedelta(minutes=45), 0.85),
    ]
    previous = [
        {
            "forecast_start": s.isoformat(),
            "price_eur_kwh": p,
            "export_tax_eur_kwh": 0.0,
            "power_w": power,
            "charge_source": source,
            "discharge_mode": mode,
        }
        for (s, p), (power, source, mode) in zip(forecast, powers_modes, strict=True)
    ]
    coordinator = _freeze_coordinator(start, forecast, previous, freeze)
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.0}
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    return coordinator, data


def test_freeze_window_stops_at_charge_slot_beyond_running_quarter():
    """§10.19: only discharge is frozen beyond the running quarter — a charge block
    depends on the actual SOC (manual actions change it), so it stays replannable."""
    coordinator, data = _freeze_with_slot_powers(
        4,
        [
            (8000.0, "none", "export"),
            (-9000.0, "grid", "none"),  # charge slot: must end the frozen prefix
            (6000.0, "none", "export"),
            (5000.0, "none", "export"),
        ],
    )
    assert data["experimental_quarter_plan"] == "experimental"
    slots = coordinator.experimental_quarter_plan["slots"]
    assert slots[0]["power_w"] == 8000.0  # running quarter still committed
    assert slots[1]["power_w"] != -9000.0  # charge slot replanned, not frozen
    assert slots[2]["power_w"] != 6000.0  # everything after the charge is replanned too


def test_freeze_window_stops_at_idle_slot_beyond_running_quarter():
    """§10.19: an idle slot beyond the running quarter also ends the frozen prefix,
    so a new cheap charge opportunity there can be planned."""
    coordinator, data = _freeze_with_slot_powers(
        4,
        [
            (8000.0, "none", "export"),
            (0.0, "none", "none"),  # idle slot: must end the frozen prefix
            (6000.0, "none", "export"),
            (5000.0, "none", "export"),
        ],
    )
    assert data["experimental_quarter_plan"] == "experimental"
    slots = coordinator.experimental_quarter_plan["slots"]
    assert slots[0]["power_w"] == 8000.0  # running quarter still committed
    # The cheap 0.20 slot is replanned and used for charging, not frozen idle.
    assert slots[1]["power_w"] < 0.0
    # The prefix after the idle slot is not frozen either.
    assert slots[2]["power_w"] != 6000.0


def test_freeze_window_keeps_discharge_chain_beyond_running_quarter():
    """§10.19: contiguous export discharge slots beyond the running quarter stay frozen."""
    coordinator, data = _freeze_with_slot_powers(
        4,
        [
            (8000.0, "none", "export"),
            (7000.0, "none", "export"),
            (6000.0, "none", "export"),
            (5000.0, "none", "export"),
        ],
    )
    slots = coordinator.experimental_quarter_plan["slots"]
    assert [s["power_w"] for s in slots[:4]] == [8000.0, 7000.0, 6000.0, 5000.0]


def test_export_below_reserve_allowed_when_net_sale_clears_floor():
    """§10.16: below the reserve, a slot whose net sale price still clears
    stored value + min profit may export at full power (NOM cannot absorb it all)."""
    settings = {
        "capacity_kwh": 20.0,
        "initial_soc_pct": 25.0,  # below the 30 % reserve
        "min_soc_pct": 10.0,
        "max_power_w": 10_000.0,
        "efficiency": 1.0,
        "min_profit_eur_per_kwh": 0.08,
        "export_tax_eur_per_kwh": 0.11,
        "export_reserve_soc_pct": 30.0,
        "initial_value_eur_per_kwh": 0.50,  # floor = 0.58
        "house_load_w": 0.0,
    }
    # Slot 0 price 0.65 keeps a charge cycle unprofitable (0.69 - 0.65 < 0.08), so
    # the sale comes from existing inventory. Slot 1: sale 0.80 - 0.11 = 0.69
    # >= 0.58 -> full export below the reserve.
    result = plan_quarters([0.65, 0.80], **settings)
    assert result.export_floor_eur_per_kwh == pytest.approx(0.58)
    assert result.power_w == pytest.approx((0.0, 10_000.0))
    assert result.soc_pct[-1] == pytest.approx(12.5)  # 2.5 kWh of 20 kWh
    # Slot 1 sale 0.60 - 0.11 = 0.49 < 0.58 -> no discharge below the reserve.
    blocked = plan_quarters([0.65, 0.60], **settings)
    assert blocked.power_w == (0.0, 0.0)
    # Boundary: sale exactly equal to the floor is allowed.
    boundary = plan_quarters([0.65, 0.69], **settings)
    assert boundary.power_w[1] == pytest.approx(10_000.0)


def test_export_below_reserve_needs_a_stored_value():
    """§10.16: without a stored value the floor is unknown and below-reserve
    export stays forbidden (previous behavior)."""
    result = plan_quarters(
        [0.20, 0.80],
        capacity_kwh=20.0,
        initial_soc_pct=25.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,
        min_profit_eur_per_kwh=0.08,
        export_tax_eur_per_kwh=0.11,
        export_reserve_soc_pct=30.0,
        house_load_w=0.0,
    )
    assert result.export_floor_eur_per_kwh is None
    assert result.power_w == (0.0, 0.0)


def test_dispatch_allows_export_below_reserve_only_with_flag():
    """§10.16 execution gate: export below the reserve needs the slot flag and
    SOC above min SOC; above the reserve no flag is needed."""
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    slot = {
        "start": now.isoformat(),
        "duration_hours": 0.25,
        "power_w": 5000.0,
        "charge_source": "none",
        "discharge_mode": "export",
        "export_below_reserve_ok": True,
    }
    inputs = {
        "now": now,
        "soc_pct": 20.0,  # below the 30 % reserve, above min SOC
        "min_soc_pct": 10.0,
        "export_reserve_soc_pct": 30.0,
        "max_charge_w": 10_000.0,
        "max_discharge_w": 10_000.0,
        "grid_import_w": 500.0,
        "battery_power_w": 0.0,
        "measurement_ages_s": (0, 0, 0, 0, 0),
        "max_measurement_age_s": 120.0,
    }
    assert current_plan_dispatch(slot, **inputs).mode == "discharge"
    # Without the flag the reserve still blocks export.
    no_flag = {**slot, "export_below_reserve_ok": False}
    assert current_plan_dispatch(no_flag, **inputs).mode == "idle"
    del no_flag["export_below_reserve_ok"]
    assert current_plan_dispatch(no_flag, **inputs).mode == "idle"
    # With the flag, SOC at/below min SOC still blocks discharge.
    assert current_plan_dispatch(slot, **{**inputs, "soc_pct": 10.0}).mode == "idle"
    # Above the reserve the flag is not needed.
    assert current_plan_dispatch(no_flag, **{**inputs, "soc_pct": 50.0}).mode == "discharge"


def test_coordinator_marks_slots_eligible_for_below_reserve_export():
    """§10.16: plan slots carry export_below_reserve_ok from the quoted net sale
    price vs the planner floor, and the floor is exposed in the plan metadata."""
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    start = now.replace(minute=15)
    second = start + timedelta(minutes=15)

    async def executor(function):
        return function()

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[(start, 0.20), (second, 0.70)],
        price_forecast_taxes={start: 0.11, second: 0.11},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: False,
            SET_TAX: 0.11,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.30)),
        demand_details={"slots": []},
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
    )
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.11}
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    plan = coordinator.experimental_quarter_plan
    # floor = 0.30 + 0.15 = 0.45; slot quotes: 0.20 - 0.11 = 0.09, 0.70 - 0.11 = 0.59
    assert plan["export_below_reserve_floor_eur_kwh"] == pytest.approx(0.45)
    flags = [slot["export_below_reserve_ok"] for slot in plan["slots"]]
    assert flags[0] is False
    assert flags[1] is True


def test_peak_planner_rejects_charges_that_cannot_clear_the_peak_margin():
    """§10.17: a charge whose cost exceeds (peak sale - min_profit) * eff^2 must not
    be sourced for a peak, even when cheap existing inventory makes the blended
    gain/sold margin pass (the 2026-12-03 16:00 UTC case: charge at 1.165 for a
    peak selling at 1.256 - 0.11 tax)."""
    settings = {
        "capacity_kwh": 10.0,
        "initial_soc_pct": 30.0,
        "min_soc_pct": 10.0,
        "max_power_w": 10_000.0,
        "efficiency": 0.97,
        "min_profit_eur_per_kwh": 0.08,
        "export_tax_eur_per_kwh": 0.11,
        "export_reserve_soc_pct": 10.0,
        "initial_value_eur_per_kwh": 0.50,
        "house_load_w": 0.0,
    }
    # Slot 0 costs 1.165; peak slots sell at 1.256 - 0.11 = 1.145. The marginal
    # round trip (1.145 - 1.165 / 0.97^2 < 0) is a loss, so slot 0 must stay idle.
    result = plan_quarters([1.165, 1.256, 1.256], **settings)
    assert result.power_w[0] == 0.0
    assert sum(1 for p in result.power_w if p > 0) >= 1
    # Control: a cheap charge slot (0.30) is still sourced for the peak.
    cheap = plan_quarters([0.30, 1.256, 1.256], **settings)
    assert cheap.power_w[0] == pytest.approx(-10_000.0)
    assert sum(1 for p in cheap.power_w if p > 0) >= 1


def test_coordinator_publishes_planned_profit_sensor_value():
    """§10.18: data['planned_profit'] carries the current plan's estimated_profit_eur."""
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    start = now.replace(minute=15)
    second = start + timedelta(minutes=15)

    async def executor(function):
        return function()

    coordinator = SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=[(start, 0.20), (second, 0.70)],
        price_forecast_taxes={},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
            SET_TAX: 0.11,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.30)),
        demand_details={"slots": []},
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
    )
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.11}
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    plan = coordinator.experimental_quarter_plan
    assert isinstance(plan.get("estimated_profit_eur"), float)
    assert data["planned_profit"] == plan["estimated_profit_eur"]
    # Unavailable plan -> sensor value cleared.
    coordinator.price_forecast = []
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    assert data["planned_profit"] is None


def test_marginal_export_candidate_gated_on_epex_price_10_36_12():
    """§10.36.12: the export part of a discharge is gated on the pure epex price,
    not on the full tariff or a blended average. With house demand 2 kW, price
    0.27, epex 0.116 and stored value 0.19 + 0.06 min profit, the export candidate
    loses money (0.116 < 0.25) so the quarter plans NOM at the house demand only."""
    prices = [0.27, 0.27]
    taxes = [0.27 - 0.116, 0.27 - 0.116]
    result = plan_quarters_marginal(
        prices,
        capacity_kwh=20.48,
        initial_soc_pct=70.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.06,
        export_tax_eur_per_kwh=taxes[0],
        initial_value_eur_per_kwh=0.19,
        export_taxes_eur_per_kwh=taxes,
        house_forecast_w=[2000.0, 2000.0],
    )
    for q in range(2):
        assert result.power_w[q] == pytest.approx(2000.0, rel=1e-3)
        assert result.discharge_modes[q] == "nom"


def test_marginal_export_chosen_when_epex_clears_cost_10_36_12():
    """§10.36.12: when the epex price itself clears cost + min profit, full-power
    export is planned (it also covers the house)."""
    prices = [0.50, 0.50]
    taxes = [0.50 - 0.35, 0.50 - 0.35]  # epex 0.35
    result = plan_quarters_marginal(
        prices,
        capacity_kwh=20.48,
        initial_soc_pct=70.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.06,
        export_tax_eur_per_kwh=taxes[0],
        initial_value_eur_per_kwh=0.19,
        export_taxes_eur_per_kwh=taxes,
        house_forecast_w=[2000.0, 2000.0],
    )
    for q in range(2):
        assert result.power_w[q] == pytest.approx(10_000.0, rel=1e-3)
        assert result.discharge_modes[q] == "export"


def test_nom_dispatch_follows_live_demand_not_planned_power_10_36_12():
    """§10.36.11/§10.36.12: a NOM slot planned at the forecast demand (2 kW) must
    still cover the actual live demand (5 kW) at execution — NOM is NOM."""
    slot = {
        "start": datetime(2026, 11, 9, 12, 0, tzinfo=UTC).isoformat(),
        "duration_hours": 0.25,
        "power_w": 2000.0,
        "discharge_mode": "nom",
    }
    inputs = {
        "now": datetime(2026, 11, 9, 12, 5, tzinfo=UTC),
        "soc_pct": 50.0,
        "min_soc_pct": 10.0,
        "export_reserve_soc_pct": 30.0,
        "max_charge_w": 10_000.0,
        "max_discharge_w": 10_000.0,
        "grid_import_w": 4000.0,
        "battery_power_w": 1000.0,
        "measurement_ages_s": (1.0, 1.0, 1.0, 1.0, 1.0),
        "max_measurement_age_s": 30.0,
    }
    plan = current_plan_dispatch(slot, **inputs)
    assert plan.mode == "discharge"
    assert plan.power_w == pytest.approx(5000.0)  # live demand, not the planned 2 kW


def test_marginal_energy_limited_slot_stays_nom_when_epex_below_cost_10_36_12():
    """§10.36.12 regression (live 2027-01-02 17:00): SOC nearly at min SOC, so the
    full-power candidate is energy-limited to ~3.3 kW while the house needs 2.9 kW.
    epex 0.1646 < stored 0.19 + 0.06, so the slot must plan NOM at the house demand
    — not an export-labelled slot at the energy-limited power."""
    result = plan_quarters_marginal(
        [0.328],
        capacity_kwh=20.48,
        initial_soc_pct=14.2,  # energy-limited to ~3.3 kW
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.06,
        export_tax_eur_per_kwh=0.328 - 0.1646,
        initial_value_eur_per_kwh=0.19,
        export_taxes_eur_per_kwh=[0.328 - 0.1646],
        house_forecast_w=[2928.0],
    )
    assert result.power_w[0] == pytest.approx(2928.0, rel=1e-3)
    assert result.discharge_modes[0] == "nom"


def test_marginal_discharge_waits_for_near_peak_price_10_36_13():
    """§10.36.13: with limited stored energy a mediocre-price quarter must not
    discharge when a clearly higher price is still coming — the discharge shifts
    to the near-peak band (within min profit of the best remaining price)."""
    # Today: mediocre 0.27 plateau, then cheaper night; tomorrow evening peak 0.40.
    prices = [0.27] * 4 + [0.25] * 4 + [0.40] * 4
    taxes = [0.15] * 12  # epex 0.12 / 0.10 / 0.25
    house = [2000.0] * 12
    result = plan_quarters_marginal(
        prices,
        capacity_kwh=20.48,
        initial_soc_pct=40.0,  # energy-limited: 8 kWh stored
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.06,
        export_tax_eur_per_kwh=taxes[0],
        initial_value_eur_per_kwh=0.10,
        export_taxes_eur_per_kwh=taxes,
        house_forecast_w=house,
    )
    # The 0.27 quarters are below best_later (0.40) - 0.06: no discharge there.
    assert all(result.power_w[q] <= 0.0 for q in range(4))
    # The 0.25 night quarters: no discharge either (they may charge as local minima).
    assert all(result.power_w[q] <= 0.0 for q in range(4, 8))
    # The 0.40 peak discharges at full power (epex 0.25 clears cost + profit).
    assert all(result.power_w[q] > 0 for q in range(8, 12))
    assert result.discharge_modes[8:12] == ("export",) * 4


def test_marginal_night_discharge_after_cheap_charge_blocked_10_36_13():
    """§10.36.13 regression (live 2027-01-02): charge at the 23:45 dip (0.2643)
    must not be followed by NOM discharge at 0.28-0.30 while a 0.35+ peak is
    still coming — the night quarters are below best_later - min profit."""
    prices = [0.2643] + [0.29] * 4 + [0.36] * 4
    taxes = [0.15] * 9
    house = [600.0] * 5 + [3000.0] * 4
    result = plan_quarters_marginal(
        prices,
        capacity_kwh=20.48,
        initial_soc_pct=10.5,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.06,
        export_tax_eur_per_kwh=taxes[0],
        initial_value_eur_per_kwh=0.21,
        export_taxes_eur_per_kwh=taxes,
        replenish_to_soc_pct=30.0,
        house_forecast_w=house,
    )
    assert result.power_w[0] < 0  # charge in the dip
    # No discharge in the 0.29 night quarters (0.29 < 0.36 - 0.06).
    assert all(result.power_w[q] <= 0.0 for q in range(1, 5))
    # Discharge only at the 0.36 peak.
    assert all(result.power_w[q] > 0 for q in range(5, 9))


def test_marginal_nom_discharge_only_at_horizon_peak_10_36_14():
    """§10.36.14: no "start early, may cost a little" band for NOM — NOM discharges
    only in quarters that are the maximum of the remaining horizon. A mediocre
    0.27 plateau followed by a 0.36 peak: nothing discharges at 0.27."""
    prices = [0.27] * 4 + [0.30] * 2 + [0.36] * 4
    taxes = [0.15] * 10
    house = [10_000.0] * 10  # demand absorbs full power at the peak -> nom label
    result = plan_quarters_marginal(
        prices,
        capacity_kwh=20.48,
        initial_soc_pct=60.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.06,
        export_tax_eur_per_kwh=taxes[0],
        initial_value_eur_per_kwh=0.10,
        export_taxes_eur_per_kwh=taxes,
        house_forecast_w=house,
    )
    # Nothing at 0.27 or 0.30: both are below the remaining peak (0.36).
    assert all(result.power_w[q] <= 0.0 for q in range(6))
    # NOM discharge only at the 0.36 peak (house demand absorbs it -> nom label).
    assert all(result.power_w[q] > 0 for q in range(6, 10))
    assert result.discharge_modes[6:10] == ("nom",) * 4


def test_marginal_reserve_topup_only_at_strict_running_minimum_10_36_14():
    """§10.36.14: the 30 % reserve top-up uses a strict running minimum — the
    +0.02 'may cost a little' tolerance must not apply to it (live 2027-01-02:
    no top-up at 00:15/0.296 while 04:00/0.276 is still coming)."""
    prices = [0.2643, 0.296, 0.294, 0.276, 0.36]
    taxes = [0.15] * 5
    house = [600.0] * 5
    result = plan_quarters_marginal(
        prices,
        capacity_kwh=20.48,
        initial_soc_pct=10.5,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.06,
        export_tax_eur_per_kwh=taxes[0],
        initial_value_eur_per_kwh=0.21,
        export_taxes_eur_per_kwh=taxes,
        replenish_to_soc_pct=30.0,
        house_forecast_w=house,
    )
    assert result.power_w[0] < 0  # charge at the 0.2643 dip
    # No top-up at 0.296/0.294 (cheaper 0.276 still coming); top-up at 0.276.
    assert result.power_w[1] == 0.0
    assert result.power_w[2] == 0.0
    assert result.power_w[3] < 0


def test_marginal_profit_is_accrual_not_double_counted_10_36_15():
    """§10.36.15: estimated profit must be accrual-based — charge costs expensed
    once at purchase, ending inventory credited, beginning inventory debited.
    Charged-then-discharged energy must not have its cost subtracted twice
    (live symptom: plan looked fine but estimated_profit was -4.4 EUR)."""
    prices = [0.10, 0.40]  # buy cheap, sell at peak
    taxes = [0.0, 0.0]
    result = plan_quarters_marginal(
        prices,
        capacity_kwh=20.48,
        initial_soc_pct=50.0,
        min_soc_pct=10.0,
        max_power_w=10_000.0,
        efficiency=1.0,  # keep the arithmetic transparent
        min_profit_eur_per_kwh=0.06,
        export_tax_eur_per_kwh=0.0,
        initial_value_eur_per_kwh=0.20,
        export_taxes_eur_per_kwh=taxes,
        house_forecast_w=[0.0, 0.0],  # pure export at full price (tax 0)
    )
    assert result.power_w[0] == pytest.approx(-10_000.0)
    assert result.power_w[1] == pytest.approx(10_000.0)
    # 2.5 kWh bought at 0.10 and sold at 0.40 -> +0.75 EUR. The draw comes from
    # the cheapest (just-charged 0.10) layer, so the remaining inventory value is
    # unchanged and the beginning-inventory debit nets out — no double count.
    assert result.profit_eur == pytest.approx(2.5 * (0.40 - 0.10), abs=1e-6)

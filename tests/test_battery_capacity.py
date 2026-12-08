"""Tests for the configurable battery capacity and the auto-tracked correction factor."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import voluptuous as vol

from custom_components.nexus_controller.config_flow import _config_schema
from custom_components.nexus_controller.const import (
    CAPACITY_CORRECTION_ALPHA,
    CAPACITY_FACTOR_MAX,
    CAPACITY_FACTOR_MIN,
    CAPACITY_FACTOR_SAMPLE_MAX,
    CAPACITY_FACTOR_SAMPLE_MIN,
    CAPACITY_SAMPLE_VERSION,
    CONF_BATTERY_CAPACITY,
    DEFAULT_BATTERY_CAPACITY_KWH,
    ONE_WAY_EFFICIENCY,
    SET_CAPACITY_CORRECTION,
    SET_CONTROL_ENABLED,
    SETTING_DEFAULTS,
)
from custom_components.nexus_controller.coordinator import NexusCoordinator
from custom_components.nexus_controller.switch import NexusCapacityCorrectionSwitch
from custom_components.nexus_controller.tracker import BatteryTracker


def _field(schema, key):
    for marker in schema.schema:
        if getattr(marker, "schema", marker) == key:
            return marker, schema.schema[marker]
    raise AssertionError(f"{key} not in schema")


def test_battery_capacity_is_the_first_config_field_with_default_20_48():
    schema = _config_schema()
    first_marker = next(iter(schema.schema))
    assert getattr(first_marker, "schema", first_marker) == CONF_BATTERY_CAPACITY
    assert first_marker.default() == DEFAULT_BATTERY_CAPACITY_KWH == 20.48


def test_battery_capacity_default_comes_from_existing_entry_values():
    marker, _ = _field(_config_schema({CONF_BATTERY_CAPACITY: 25.0}), CONF_BATTERY_CAPACITY)
    assert marker.default() == 25.0


def test_battery_capacity_validator_accepts_kwh_range_and_coerces_strings():
    _, validator = _field(_config_schema(), CONF_BATTERY_CAPACITY)
    assert validator(20.48) == 20.48
    assert validator("25") == 25.0
    assert validator(35) == 35.0
    for bad in (0, -5, 100.5, "abc", None):
        with pytest.raises(vol.Invalid):
            validator(bad)


def _coordinator(entry_data: dict, entry_options: dict) -> NexusCoordinator:
    class _FakeCoordinator(NexusCoordinator):
        def __init__(self) -> None:
            self.entry = SimpleNamespace(data=entry_data, options=entry_options)

    return _FakeCoordinator()


def test_capacity_prefers_options_over_data_and_falls_back_to_default():
    assert (
        _coordinator({}, {CONF_BATTERY_CAPACITY: 25.0}).battery_capacity_kwh == 25.0
    )
    assert _coordinator({CONF_BATTERY_CAPACITY: 22.0}, {}).battery_capacity_kwh == 22.0
    assert _coordinator({}, {}).battery_capacity_kwh == DEFAULT_BATTERY_CAPACITY_KWH == 20.48
    assert (
        _coordinator({CONF_BATTERY_CAPACITY: "junk"}, {}).battery_capacity_kwh
        == DEFAULT_BATTERY_CAPACITY_KWH
    )


def test_capacity_correction_is_enabled_by_default():
    assert SETTING_DEFAULTS[SET_CAPACITY_CORRECTION] is True


def _tracking_coordinator(
    *,
    correction: bool = True,
    control: bool = True,
    capacity: float = DEFAULT_BATTERY_CAPACITY_KWH,
    factor: float = 1.0,
    commitment: dict | None = None,
    track: dict | None = None,
) -> NexusCoordinator:
    class _FakeCoordinator(NexusCoordinator):
        def __init__(self) -> None:
            self.entry = SimpleNamespace(
                data={}, options={CONF_BATTERY_CAPACITY: capacity}
            )
            self.settings = {
                **SETTING_DEFAULTS,
                SET_CAPACITY_CORRECTION: correction,
                SET_CONTROL_ENABLED: control,
            }
            self._capacity_factor = factor
            self._export_tax_auto_off_done = False
            self._slot_soc_track = track
            self._quarter_commitment = commitment
            self._manual_mode = None
            self.tracker = BatteryTracker(capacity)
            self._store = SimpleNamespace(async_delay_save=MagicMock())

    return _FakeCoordinator()


def test_effective_capacity_divides_by_tracked_factor_only_when_enabled():
    coordinator = _tracking_coordinator(factor=0.9)
    assert coordinator.effective_capacity_kwh == pytest.approx(20.48 / 0.9)
    off = _tracking_coordinator(correction=False, factor=0.9)
    assert off.effective_capacity_kwh == 20.48
    neutral = _tracking_coordinator(factor=1.0)
    assert neutral.effective_capacity_kwh == 20.48


def test_effective_capacity_clamps_extreme_factors():
    low = _tracking_coordinator(factor=0.1)
    assert low.effective_capacity_kwh == pytest.approx(20.48 / CAPACITY_FACTOR_MIN)
    high = _tracking_coordinator(factor=99.0)
    assert high.effective_capacity_kwh == pytest.approx(20.48 / CAPACITY_FACTOR_MAX)


def test_factor_sample_uses_actual_discharge_energy_only():
    """§10.29: sample = configured / implied, implied from ACTUAL discharged energy."""
    sample = NexusCoordinator._capacity_factor_sample
    # 2.0 kWh discharged, SOC -10 pp, capacity 20, eff 1.0 -> implied 20 kWh -> 1.0
    assert sample(2.0, -10.0, 20.0, 1.0) == pytest.approx(1.0)
    # implied 25 kWh (battery bigger than configured) -> factor 0.8
    assert sample(2.0, -8.0, 20.0, 1.0) == pytest.approx(0.8)
    # no discharge energy -> skip (charge/idle quarters never calibrate)
    assert sample(0.0, -10.0, 20.0, 1.0) is None
    assert sample(-2.0, 10.0, 20.0, 1.0) is None
    # too-small movements -> skip
    assert sample(0.2, -10.0, 20.0, 1.0) is None
    assert sample(2.0, -0.1, 20.0, 1.0) is None
    # clamps
    assert sample(2.0, -20.0, 20.0, 1.0) == CAPACITY_FACTOR_SAMPLE_MAX  # implied 10 -> 2.0
    assert sample(2.0, -2.5, 20.0, 1.0) == CAPACITY_FACTOR_SAMPLE_MIN  # implied 80 -> 0.25


def test_update_capacity_factor_folds_finished_discharge_into_ema():
    committed_start = datetime(2026, 11, 12, 12, 0, tzinfo=UTC)
    coordinator = _tracking_coordinator(
        commitment={
            "forecast_start": committed_start.isoformat(),
            "power_w": 10000.0,  # discharge commitment
            "duration_hours": 0.25,
        },
        track={"start": committed_start.timestamp(), "soc_start": 60.0},
    )

    next_quarter = datetime(2026, 11, 12, 12, 15, tzinfo=UTC)
    coordinator._update_capacity_factor(53.0, next_quarter, discharge_energy_kwh=2.0)

    sample = NexusCoordinator._capacity_factor_sample(
        2.0, 53.0 - 60.0, DEFAULT_BATTERY_CAPACITY_KWH, ONE_WAY_EFFICIENCY
    )
    assert sample is not None
    expected = 1.0 + CAPACITY_CORRECTION_ALPHA * (sample - 1.0)
    assert coordinator._capacity_factor == pytest.approx(expected)
    assert coordinator.tracker.capacity_kwh == pytest.approx(20.48 / expected)
    assert coordinator._slot_soc_track is None
    coordinator._store.async_delay_save.assert_called_once()


def test_update_capacity_factor_ignores_charge_running_mismatched_or_disabled_cases():
    committed_start = datetime(2026, 11, 12, 12, 0, tzinfo=UTC)
    discharge = {
        "forecast_start": committed_start.isoformat(),
        "power_w": 10000.0,
        "duration_hours": 0.25,
    }
    charge = {
        "forecast_start": committed_start.isoformat(),
        "power_w": -10000.0,  # §10.29: charge quarters never calibrate
        "duration_hours": 0.25,
    }
    track = {"start": committed_start.timestamp(), "soc_start": 60.0}
    next_quarter = datetime(2026, 11, 12, 12, 15, tzinfo=UTC)

    still_running = _tracking_coordinator(commitment=discharge, track=track)
    still_running._update_capacity_factor(53.0, committed_start, 2.0)
    assert still_running._capacity_factor == 1.0

    wrong_track = _tracking_coordinator(
        commitment=discharge, track={"start": 0.0, "soc_start": 60.0}
    )
    wrong_track._update_capacity_factor(53.0, next_quarter, 2.0)
    assert wrong_track._capacity_factor == 1.0

    disabled = _tracking_coordinator(correction=False, commitment=discharge, track=track)
    disabled._update_capacity_factor(53.0, next_quarter, 2.0)
    assert disabled._capacity_factor == 1.0

    no_control = _tracking_coordinator(control=False, commitment=discharge, track=track)
    no_control._update_capacity_factor(53.0, next_quarter, 2.0)
    assert no_control._capacity_factor == 1.0

    # charge commitment with actual energy present: still ignored (§10.29)
    charge_coord = _tracking_coordinator(commitment=charge, track=track)
    charge_coord._update_capacity_factor(53.0, next_quarter, -2.0)
    assert charge_coord._capacity_factor == 1.0

    # discharge commitment but no actual energy fetched: ignored
    no_energy = _tracking_coordinator(commitment=discharge, track=track)
    no_energy._update_capacity_factor(53.0, next_quarter)
    assert no_energy._capacity_factor == 1.0


def test_update_capacity_factor_clamps_ema_to_ten_percent_bounds():
    committed_start = datetime(2026, 11, 12, 12, 0, tzinfo=UTC)
    coordinator = _tracking_coordinator(
        factor=CAPACITY_FACTOR_MIN,
        commitment={
            "forecast_start": committed_start.isoformat(),
            "power_w": 10000.0,
            "duration_hours": 0.25,
        },
        track={"start": committed_start.timestamp(), "soc_start": 60.0},
    )
    coordinator._update_capacity_factor(55.0, datetime(2026, 11, 12, 12, 15, tzinfo=UTC), 2.0)
    assert coordinator._capacity_factor == CAPACITY_FACTOR_MIN == 0.9
    coordinator2 = _tracking_coordinator(
        factor=CAPACITY_FACTOR_MAX,
        commitment={
            "forecast_start": committed_start.isoformat(),
            "power_w": 10000.0,
            "duration_hours": 0.25,
        },
        track={"start": committed_start.timestamp(), "soc_start": 60.0},
    )
    coordinator2._update_capacity_factor(40.0, datetime(2026, 11, 12, 12, 15, tzinfo=UTC), 2.0)
    assert coordinator2._capacity_factor == CAPACITY_FACTOR_MAX == 1.1


def test_tracker_data_persists_factor_sample_version_and_state_ignores_it():
    coordinator = _tracking_coordinator(factor=0.91)
    data = coordinator._tracker_data()
    assert data["capacity_factor"] == 0.91
    assert data["capacity_sample_version"] == CAPACITY_SAMPLE_VERSION
    assert "stored_value" in data
    state = BatteryTracker.state_from_dict(data)
    assert state.stored_value == data["stored_value"]


def test_set_setting_capacity_correction_triggers_replan():
    coordinator = SimpleNamespace(settings=dict(SETTING_DEFAULTS), _quarter_refresh_pending=False)
    NexusCoordinator.set_setting(coordinator, SET_CAPACITY_CORRECTION, False)
    assert coordinator.settings[SET_CAPACITY_CORRECTION] is False
    assert coordinator._quarter_refresh_pending is True


def test_capacity_correction_switch_toggles_the_setting():
    coordinator = SimpleNamespace(
        entry=SimpleNamespace(entry_id="test"),
        settings={SET_CAPACITY_CORRECTION: True},
        async_add_listener=MagicMock(return_value=lambda: None),
        set_setting=MagicMock(),
    )
    switch = NexusCapacityCorrectionSwitch(coordinator)
    switch.async_write_ha_state = MagicMock()

    asyncio.run(switch.async_turn_off())
    coordinator.set_setting.assert_called_once_with(SET_CAPACITY_CORRECTION, False)
    assert switch.is_on is True  # settings dict unchanged by the mock

    asyncio.run(switch.async_turn_on())
    coordinator.set_setting.assert_called_with(SET_CAPACITY_CORRECTION, True)

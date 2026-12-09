"""Tests for the fixed manual charge/discharge plan blocks (§10.30)."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from custom_components.nexus_controller.const import (
    MANUAL_PLAN_SETTING_KEYS,
    MAX_BATTERY_POWER_W,
    SET_MANUAL_PLAN_CHARGE_HOUR,
    SET_MANUAL_PLAN_CHARGE_MINUTE,
    SET_MANUAL_PLAN_CHARGE_QUARTERS,
    SET_MANUAL_PLAN_DISCHARGE_HOUR,
    SET_MANUAL_PLAN_DISCHARGE_MINUTE,
    SET_MANUAL_PLAN_DISCHARGE_QUARTERS,
    SET_MANUAL_PLAN_REPEAT,
    SETTING_DEFAULTS,
)
from custom_components.nexus_controller.coordinator import (
    NexusCoordinator,
    manual_plan_blocks,
)

UTC = UTC


def _coordinator(settings=None):
    base = dict(SETTING_DEFAULTS)
    base.update(settings or {})
    coordinator = SimpleNamespace(
        settings=base,
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        _manual_plan_anchors={},
    )
    coordinator.manual_plan_blocks = (
        lambda now: NexusCoordinator.manual_plan_blocks(coordinator, now)
    )

    def _overrides(now, forecast):
        return NexusCoordinator._manual_plan_slot_overrides(coordinator, now, forecast)

    coordinator._manual_plan_slot_overrides = _overrides
    return coordinator


def _forecast(start: datetime, count: int):
    return [(start + timedelta(minutes=15 * i), 0.20, 0.25) for i in range(count)]


def test_no_blocks_by_default():
    coordinator = _coordinator()
    now = datetime(2026, 12, 9, 12, 7, tzinfo=UTC)
    assert NexusCoordinator.manual_plan_blocks(coordinator, now) == []
    assert NexusCoordinator._manual_plan_slot_overrides(coordinator, now, _forecast(now, 8)) == {}


def test_charge_block_next_occurrence_today():
    coordinator = _coordinator({
        SET_MANUAL_PLAN_CHARGE_HOUR: 14,
        SET_MANUAL_PLAN_CHARGE_MINUTE: 30,
        SET_MANUAL_PLAN_CHARGE_QUARTERS: 4,
    })
    now = datetime(2026, 12, 9, 12, 7, tzinfo=UTC)
    blocks = NexusCoordinator.manual_plan_blocks(coordinator, now)
    assert blocks == [{
        "direction": "charge",
        "start": datetime(2026, 12, 9, 14, 30, tzinfo=UTC).isoformat(),
        "quarters": 4,
    }]


def test_block_in_the_past_moves_to_tomorrow():
    coordinator = _coordinator({
        SET_MANUAL_PLAN_DISCHARGE_HOUR: 2,
        SET_MANUAL_PLAN_DISCHARGE_MINUTE: 0,
        SET_MANUAL_PLAN_DISCHARGE_QUARTERS: 8,
    })
    now = datetime(2026, 12, 9, 12, 7, tzinfo=UTC)
    blocks = NexusCoordinator.manual_plan_blocks(coordinator, now)
    assert blocks[0]["start"] == datetime(2026, 12, 10, 2, 0, tzinfo=UTC).isoformat()


def test_block_starting_in_current_quarter_applies_now():
    coordinator = _coordinator({
        SET_MANUAL_PLAN_CHARGE_HOUR: 12,
        SET_MANUAL_PLAN_CHARGE_MINUTE: 0,
        SET_MANUAL_PLAN_CHARGE_QUARTERS: 2,
    })
    now = datetime(2026, 12, 9, 12, 7, tzinfo=UTC)  # inside the 12:00 quarter
    blocks = NexusCoordinator.manual_plan_blocks(coordinator, now)
    assert blocks[0]["start"] == datetime(2026, 12, 9, 12, 0, tzinfo=UTC).isoformat()


def test_minute_is_snapped_to_quarter_and_values_clamped():
    coordinator = _coordinator({
        SET_MANUAL_PLAN_CHARGE_HOUR: 30,  # clamped to 23
        SET_MANUAL_PLAN_CHARGE_MINUTE: 37,  # snapped to 30
        SET_MANUAL_PLAN_CHARGE_QUARTERS: 500,  # clamped to 96
    })
    now = datetime(2026, 12, 9, 12, 7, tzinfo=UTC)
    blocks = NexusCoordinator.manual_plan_blocks(coordinator, now)
    # 23:30 is still ahead of 12:07, so the block starts today.
    assert blocks[0]["start"] == datetime(2026, 12, 9, 23, 30, tzinfo=UTC).isoformat()
    assert blocks[0]["quarters"] == 96


def test_charge_and_discharge_blocks_coexist():
    coordinator = _coordinator({
        SET_MANUAL_PLAN_CHARGE_HOUR: 2,
        SET_MANUAL_PLAN_CHARGE_MINUTE: 0,
        SET_MANUAL_PLAN_CHARGE_QUARTERS: 8,
        SET_MANUAL_PLAN_DISCHARGE_HOUR: 18,
        SET_MANUAL_PLAN_DISCHARGE_MINUTE: 45,
        SET_MANUAL_PLAN_DISCHARGE_QUARTERS: 4,
    })
    now = datetime(2026, 12, 9, 12, 7, tzinfo=UTC)
    blocks = NexusCoordinator.manual_plan_blocks(coordinator, now)
    directions = {block["direction"] for block in blocks}
    assert directions == {"charge", "discharge"}


def test_overrides_force_max_power_on_block_quarters_only():
    coordinator = _coordinator({
        SET_MANUAL_PLAN_CHARGE_HOUR: 13,
        SET_MANUAL_PLAN_CHARGE_MINUTE: 15,
        SET_MANUAL_PLAN_CHARGE_QUARTERS: 2,
    })
    now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    forecast = _forecast(now, 8)
    overrides = NexusCoordinator._manual_plan_slot_overrides(coordinator, now, forecast)
    expected_start = datetime(2026, 12, 9, 13, 15, tzinfo=UTC)
    assert set(overrides) == {
        expected_start.timestamp(),
        (expected_start + timedelta(minutes=15)).timestamp(),
    }
    for override in overrides.values():
        assert override["power_w"] == -float(MAX_BATTERY_POWER_W)
        assert override["charge_source"] == "grid"


def test_discharge_override_is_fixed_export_and_charge_wins_on_overlap():
    coordinator = _coordinator({
        SET_MANUAL_PLAN_CHARGE_HOUR: 13,
        SET_MANUAL_PLAN_CHARGE_MINUTE: 0,
        SET_MANUAL_PLAN_CHARGE_QUARTERS: 4,
        SET_MANUAL_PLAN_DISCHARGE_HOUR: 13,
        SET_MANUAL_PLAN_DISCHARGE_MINUTE: 30,
        SET_MANUAL_PLAN_DISCHARGE_QUARTERS: 4,
    })
    now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    overrides = NexusCoordinator._manual_plan_slot_overrides(coordinator, now, _forecast(now, 12))
    charge_start = datetime(2026, 12, 9, 13, 0, tzinfo=UTC).timestamp()
    discharge_start = datetime(2026, 12, 9, 13, 30, tzinfo=UTC).timestamp()
    # Overlapping quarters (13:30, 13:45) are charged, not discharged.
    assert overrides[charge_start]["power_w"] == -float(MAX_BATTERY_POWER_W)
    assert overrides[discharge_start]["power_w"] == -float(MAX_BATTERY_POWER_W)
    later = datetime(2026, 12, 9, 14, 15, tzinfo=UTC).timestamp()
    assert overrides[later]["power_w"] == float(MAX_BATTERY_POWER_W)
    assert overrides[later]["discharge_mode"] == "export"
    assert overrides[later]["export_below_reserve_ok"] is True


def test_cancel_resets_all_manual_plan_settings_and_replans():
    coordinator = _coordinator({
        SET_MANUAL_PLAN_CHARGE_HOUR: 3,
        SET_MANUAL_PLAN_CHARGE_QUARTERS: 8,
        SET_MANUAL_PLAN_DISCHARGE_QUARTERS: 4,
    })
    coordinator._manual_plan_anchors = {"charge": {"start": "2026-12-10T03:00:00+00:00"}}
    coordinator._quarter_refresh_pending = False
    coordinator.async_refresh = AsyncMock()

    asyncio.run(NexusCoordinator.async_cancel_manual_plan(coordinator))

    for key in MANUAL_PLAN_SETTING_KEYS:
        assert coordinator.settings[key] == SETTING_DEFAULTS[key]
    assert coordinator._manual_plan_anchors == {}
    assert coordinator._quarter_refresh_pending is True
    coordinator.async_refresh.assert_awaited_once()


def test_set_setting_triggers_replan_for_manual_plan_keys():
    coordinator = _coordinator()
    coordinator._quarter_refresh_pending = False
    NexusCoordinator.set_setting(coordinator, SET_MANUAL_PLAN_CHARGE_QUARTERS, 4.0)
    assert coordinator._quarter_refresh_pending is True
    assert coordinator.settings[SET_MANUAL_PLAN_CHARGE_QUARTERS] == 4.0


def test_one_shot_block_is_consumed_after_its_window():
    settings = {
        SET_MANUAL_PLAN_CHARGE_HOUR: 2,
        SET_MANUAL_PLAN_CHARGE_MINUTE: 0,
        SET_MANUAL_PLAN_CHARGE_QUARTERS: 8,
    }
    anchor = {
        "charge": {
            "start": datetime(2026, 12, 9, 2, 0, tzinfo=UTC).isoformat(),
            "hour": 2,
            "minute": 0,
            "quarters": 8,
        }
    }
    # 05:00 is past the anchored 02:00 + 8 quarters (04:00) window: consumed.
    now = datetime(2026, 12, 9, 5, 0, tzinfo=UTC)
    blocks, anchors = manual_plan_blocks(settings, "UTC", now, anchor)
    assert blocks == []
    assert anchors == anchor


def test_one_shot_block_still_active_inside_its_window():
    settings = {
        SET_MANUAL_PLAN_CHARGE_HOUR: 2,
        SET_MANUAL_PLAN_CHARGE_MINUTE: 0,
        SET_MANUAL_PLAN_CHARGE_QUARTERS: 8,
    }
    anchor = {
        "charge": {
            "start": datetime(2026, 12, 9, 2, 0, tzinfo=UTC).isoformat(),
            "hour": 2,
            "minute": 0,
            "quarters": 8,
        }
    }
    blocks, _ = manual_plan_blocks(settings, "UTC", datetime(2026, 12, 9, 3, 0, tzinfo=UTC), anchor)
    assert [block["direction"] for block in blocks] == ["charge"]
    assert blocks[0]["start"] == datetime(2026, 12, 9, 2, 0, tzinfo=UTC).isoformat()


def test_one_shot_block_reanchors_when_the_block_is_changed():
    settings = {
        SET_MANUAL_PLAN_CHARGE_HOUR: 2,
        SET_MANUAL_PLAN_CHARGE_MINUTE: 0,
        SET_MANUAL_PLAN_CHARGE_QUARTERS: 4,  # changed from the anchored 8
    }
    anchor = {
        "charge": {
            "start": datetime(2026, 12, 9, 2, 0, tzinfo=UTC).isoformat(),
            "hour": 2,
            "minute": 0,
            "quarters": 8,
        }
    }
    now = datetime(2026, 12, 9, 5, 0, tzinfo=UTC)
    blocks, anchors = manual_plan_blocks(settings, "UTC", now, anchor)
    # Re-anchored to the next occurrence (tomorrow 02:00), so it fires again.
    assert blocks[0]["start"] == datetime(2026, 12, 10, 2, 0, tzinfo=UTC).isoformat()
    assert anchors["charge"]["quarters"] == 4
    assert anchors["charge"]["start"] == datetime(2026, 12, 10, 2, 0, tzinfo=UTC).isoformat()


def test_repeat_switch_ignores_the_anchor_and_uses_the_next_occurrence():
    settings = {
        SET_MANUAL_PLAN_CHARGE_HOUR: 2,
        SET_MANUAL_PLAN_CHARGE_MINUTE: 0,
        SET_MANUAL_PLAN_CHARGE_QUARTERS: 8,
        SET_MANUAL_PLAN_REPEAT: True,
    }
    anchor = {
        "charge": {
            "start": datetime(2026, 12, 9, 2, 0, tzinfo=UTC).isoformat(),
            "hour": 2,
            "minute": 0,
            "quarters": 8,
        }
    }
    now = datetime(2026, 12, 9, 5, 0, tzinfo=UTC)
    blocks, anchors = manual_plan_blocks(settings, "UTC", now, anchor)
    assert blocks[0]["start"] == datetime(2026, 12, 10, 2, 0, tzinfo=UTC).isoformat()
    assert "charge" not in anchors  # no anchor needed while repeating

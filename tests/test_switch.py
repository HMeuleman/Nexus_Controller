"""Tests for the battery control switch restore behavior after a restart."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from custom_components.nexus_controller.const import SET_CONTROL_ENABLED
from custom_components.nexus_controller.switch import NexusControlSwitch


def _switch(state: str | None, fail: bool = False):
    coordinator = SimpleNamespace(
        entry=SimpleNamespace(entry_id="test"),
        settings={SET_CONTROL_ENABLED: False},
        async_add_listener=MagicMock(return_value=lambda: None),
    )

    async def set_control(enabled: bool) -> None:
        if fail:
            raise RuntimeError("boom")
        coordinator.settings[SET_CONTROL_ENABLED] = enabled

    coordinator.async_set_control = AsyncMock(side_effect=set_control)
    switch = NexusControlSwitch(coordinator)
    switch.async_get_last_state = AsyncMock(
        return_value=None if state is None else SimpleNamespace(state=state)
    )
    switch.async_write_ha_state = MagicMock()
    return switch, coordinator


def test_control_switch_restores_on_after_restart():
    switch, coordinator = _switch("on")

    asyncio.run(switch.async_added_to_hass())

    coordinator.async_set_control.assert_awaited_once_with(True)
    assert switch.is_on is True
    switch.async_write_ha_state.assert_called_once()


def test_control_switch_restores_off_after_restart():
    switch, coordinator = _switch("off")

    asyncio.run(switch.async_added_to_hass())

    coordinator.async_set_control.assert_awaited_once_with(False)
    assert switch.is_on is False


def test_control_switch_without_stored_state_stays_default():
    switch, coordinator = _switch(None)

    asyncio.run(switch.async_added_to_hass())

    coordinator.async_set_control.assert_not_awaited()
    assert switch.is_on is False


def test_control_switch_survives_restore_failure():
    switch, coordinator = _switch("on", fail=True)

    asyncio.run(switch.async_added_to_hass())

    coordinator.async_set_control.assert_awaited_once_with(True)
    switch.async_write_ha_state.assert_called_once()


def _auto_off_coordinator(monkeypatch, *, tax_on: bool = True, done: bool = False, tz="UTC"):
    from custom_components.nexus_controller import coordinator as coordinator_module
    from custom_components.nexus_controller.const import (
        EXPORT_TAX_AUTO_OFF_DATE,
        SET_EXPORT_INCLUDES_TAX,
        SETTING_DEFAULTS,
    )

    monkeypatch.setattr(
        coordinator_module.persistent_notification, "async_create", MagicMock()
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone=tz)),
        settings={**SETTING_DEFAULTS, SET_EXPORT_INCLUDES_TAX: tax_on},
        _export_tax_auto_off_done=done,
        _quarter_refresh_pending=False,
        _store=SimpleNamespace(async_delay_save=MagicMock()),
        _tracker_data=lambda: {"export_tax_auto_off_done": done},
    )
    coordinator.set_setting = lambda key, value: coordinator_module.NexusCoordinator.set_setting(
        coordinator, key, value
    )
    return coordinator, coordinator_module, SET_EXPORT_INCLUDES_TAX, EXPORT_TAX_AUTO_OFF_DATE


def test_export_tax_switch_is_not_touched_before_2027(monkeypatch):
    from datetime import UTC, datetime

    coordinator, module, key, _ = _auto_off_coordinator(monkeypatch)
    module.NexusCoordinator._maybe_auto_disable_export_tax(
        coordinator, datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
    )
    assert coordinator._export_tax_auto_off_done is False
    assert coordinator.settings[key] is True
    coordinator._store.async_delay_save.assert_not_called()


def test_export_tax_switch_turns_off_once_on_2027_01_01(monkeypatch):
    from datetime import UTC, datetime

    coordinator, module, key, _ = _auto_off_coordinator(monkeypatch)
    module.NexusCoordinator._maybe_auto_disable_export_tax(
        coordinator, datetime(2027, 1, 1, 0, 0, tzinfo=UTC)
    )
    assert coordinator._export_tax_auto_off_done is True
    assert coordinator.settings[key] is False
    assert coordinator._quarter_refresh_pending is True  # replan requested
    coordinator._store.async_delay_save.assert_called_once()
    module.persistent_notification.async_create.assert_called_once()

    # A second run (e.g. next refresh) must not flip anything again, so a manual
    # switch back on for testing stays untouched.
    coordinator.settings[key] = True
    module.NexusCoordinator._maybe_auto_disable_export_tax(
        coordinator, datetime(2027, 6, 1, tzinfo=UTC)
    )
    assert coordinator.settings[key] is True


def test_export_tax_auto_off_marks_done_when_already_off(monkeypatch):
    from datetime import UTC, datetime

    coordinator, module, key, _ = _auto_off_coordinator(monkeypatch, tax_on=False)
    module.NexusCoordinator._maybe_auto_disable_export_tax(
        coordinator, datetime(2027, 1, 2, tzinfo=UTC)
    )
    assert coordinator._export_tax_auto_off_done is True
    assert coordinator.settings[key] is False
    module.persistent_notification.async_create.assert_not_called()


def test_export_tax_auto_off_uses_local_midnight(monkeypatch):
    from datetime import UTC, datetime

    # 2026-12-31 23:30 UTC is already 2027-01-01 00:30 in Europe/Amsterdam (CET).
    coordinator, module, key, auto_off_date = _auto_off_coordinator(
        monkeypatch, tz="Europe/Amsterdam"
    )
    module.NexusCoordinator._maybe_auto_disable_export_tax(
        coordinator, datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
    )
    assert auto_off_date.year == 2027 and auto_off_date.month == 1 and auto_off_date.day == 1
    assert coordinator._export_tax_auto_off_done is True
    assert coordinator.settings[key] is False

    # One hour earlier it is still 2026 locally and nothing happens.
    coordinator2, module2, key2, _ = _auto_off_coordinator(monkeypatch, tz="Europe/Amsterdam")
    module2.NexusCoordinator._maybe_auto_disable_export_tax(
        coordinator2, datetime(2026, 12, 31, 22, 30, tzinfo=UTC)
    )
    assert coordinator2._export_tax_auto_off_done is False
    assert coordinator2.settings[key2] is True


def test_export_tax_auto_off_flag_is_persisted_in_tracker_data(monkeypatch):
    coordinator, module, _, _ = _auto_off_coordinator(monkeypatch, done=True)
    data = module.NexusCoordinator._tracker_data(
        SimpleNamespace(
            tracker=SimpleNamespace(as_dict=lambda: {"stored_value": 0.1}),
            _capacity_factor=1.0,
            _export_tax_auto_off_done=True,
        )
    )
    assert data["export_tax_auto_off_done"] is True
    assert data["capacity_factor"] == 1.0
    assert coordinator._export_tax_auto_off_done is True

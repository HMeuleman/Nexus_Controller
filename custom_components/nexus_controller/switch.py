"""Switches for Nexus Controller."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_INVERTER_POWER,
    DEBUG_SNAPSHOT_SWITCH,
    DOMAIN,
    MANUAL_CHARGE,
    MANUAL_DISCHARGE,
    SET_CAPACITY_CORRECTION,
    SET_CONTROL_ENABLED,
    SET_EXPORT_INCLUDES_TAX,
    SET_MANUAL_PLAN_REPEAT,
    SET_PLANNER_OVERRIDE,
    SET_POWERSAVE_ENABLED,
    SET_SOLAR_ML_PLANNER,
)
from .coordinator import NexusCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create the control and export-tax switches."""
    coordinator: NexusCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            NexusControlSwitch(coordinator),
            NexusExportTaxSwitch(coordinator),
            NexusPlannerSwitch(coordinator),
            NexusSolarMlPlannerSwitch(coordinator),
            NexusCapacityCorrectionSwitch(coordinator),
            NexusPowerSaveSwitch(coordinator),
            NexusManualSwitch(coordinator, MANUAL_CHARGE, "charge"),
            NexusManualSwitch(coordinator, MANUAL_DISCHARGE, "discharge"),
            NexusManualPlanRepeatSwitch(coordinator),
            NexusDebugSnapshotSwitch(coordinator),
        ]
    )


class _NexusSwitch(CoordinatorEntity[NexusCoordinator], SwitchEntity):
    _attr_has_entity_name = True
    _key: str

    def __init__(self, coordinator: NexusCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_translation_key = self._key
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{self._key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name="Nexus Controller",
            manufacturer="Nexus Controller",
            model="Solis Modbus entity bridge",
        )

    @property
    def is_on(self) -> bool:
        """Return the current setting."""
        return bool(self.coordinator.settings[self._key])


class NexusManualSwitch(CoordinatorEntity[NexusCoordinator], SwitchEntity):
    """Time-limited maximum charge or discharge; clears itself and is always off after a restart."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: NexusCoordinator, key: str, mode: str) -> None:
        super().__init__(coordinator)
        self._mode = mode
        self._attr_translation_key = key
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name="Nexus Controller",
            manufacturer="Nexus Controller",
            model="Solis Modbus entity bridge",
        )

    @property
    def is_on(self) -> bool:
        """Whether this override is running."""
        return self.coordinator.manual_mode == self._mode

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start the override; refused while the opposite one is running."""
        await self.coordinator.async_set_manual(self._mode, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop the override."""
        await self.coordinator.async_set_manual(self._mode, False)


class NexusControlSwitch(_NexusSwitch, RestoreEntity):
    """Lets the integration drive the battery; restores the last choice after a restart."""

    _key = SET_CONTROL_ENABLED
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_added_to_hass(self) -> None:
        """Restore the previous control state; defaults to off when nothing was stored."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is None or last.state not in ("on", "off"):
            return
        _LOGGER.info(
            "Restoring battery control switch state after restart: %s", last.state
        )
        try:
            await self.coordinator.async_set_control(last.state == "on")
        except Exception:
            _LOGGER.exception(
                "Restoring battery control state failed; keeping default off"
            )
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start controlling the battery."""
        await self.coordinator.async_set_control(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Release the battery back to the inverter."""
        await self.coordinator.async_set_control(False)


class NexusPlannerSwitch(_NexusSwitch):
    """Select the planner without enabling battery control."""

    _key = SET_PLANNER_OVERRIDE
    _attr_entity_category = EntityCategory.CONFIG

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Select planner decisions without enabling battery control."""
        await self.coordinator.async_set_planner_override(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Return to the existing strategy."""
        await self.coordinator.async_set_planner_override(False)


class NexusSolarMlPlannerSwitch(_NexusSwitch):
    """Select the ML solar hourly forecast as planner input instead of the internal forecaster."""

    _key = SET_SOLAR_ML_PLANNER
    _attr_entity_category = EntityCategory.CONFIG

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Use the ML hourly forecast for planning."""
        self.coordinator.set_setting(self._key, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Use the internal learned solar forecast for planning."""
        self.coordinator.set_setting(self._key, False)
        self.async_write_ha_state()


class NexusCapacityCorrectionSwitch(_NexusSwitch):
    """Auto-track a capacity correction factor from planned versus measured SOC."""

    _key = SET_CAPACITY_CORRECTION
    _attr_entity_category = EntityCategory.CONFIG

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the auto-tracked capacity correction."""
        self.coordinator.set_setting(self._key, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Plan with the configured capacity as-is."""
        self.coordinator.set_setting(self._key, False)
        self.async_write_ha_state()


class NexusPowerSaveSwitch(_NexusSwitch, RestoreEntity):
    """Explicitly enable optional inverter powersave and restore the user's choice."""

    _key = SET_POWERSAVE_ENABLED
    _attr_entity_category = EntityCategory.CONFIG

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (
            (last := await self.async_get_last_state()) is not None
            and last.state == "on"
            and self.coordinator.configured_entity_id(CONF_INVERTER_POWER)
        ):
            await self.coordinator.async_set_powersave(True)
            self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_powersave(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_powersave(False)


class NexusExportTaxSwitch(_NexusSwitch, RestoreEntity):
    """Whether exported energy is paid including taxes (2026) or without (2027 onwards)."""

    _key = SET_EXPORT_INCLUDES_TAX
    _attr_entity_category = EntityCategory.CONFIG

    async def async_added_to_hass(self) -> None:
        """Restore the last choice."""
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self.coordinator.set_setting(self._key, last.state == "on")
            self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Value exported energy including taxes."""
        self.coordinator.set_setting(self._key, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Value exported energy without taxes."""
        self.coordinator.set_setting(self._key, False)
        self.async_write_ha_state()


class NexusManualPlanRepeatSwitch(_NexusSwitch):
    """Repeat the manual plan blocks daily instead of firing them once (§10.30)."""

    _key = SET_MANUAL_PLAN_REPEAT
    _attr_entity_category = EntityCategory.CONFIG

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Repeat manual blocks daily at their start time."""
        self.coordinator.set_setting(self._key, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Fire each manual block once at its next occurrence, then consume it."""
        self.coordinator.set_setting(self._key, False)
        self.async_write_ha_state()


class NexusDebugSnapshotSwitch(CoordinatorEntity[NexusCoordinator], SwitchEntity):
    """One-shot 'click' switch: fetch the last debug_snapshot_hours of history into a
    downloadable bundle under /local/nexus_controller_debug/<stamp>/ (§10.22)."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = DEBUG_SNAPSHOT_SWITCH

    def __init__(self, coordinator: NexusCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{DEBUG_SNAPSHOT_SWITCH}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name="Nexus Controller",
            manufacturer="Nexus Controller",
            model="Solis Modbus entity bridge",
        )

    @property
    def is_on(self) -> bool:
        """On only while a snapshot is being written."""
        return bool(getattr(self.coordinator, "_debug_snapshot_running", False))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Write the snapshot, then the switch reads off again."""
        await self.coordinator.async_debug_snapshot()
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Nothing to stop; the switch is a one-shot action."""

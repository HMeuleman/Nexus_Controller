"""Buttons for Nexus Controller."""

from __future__ import annotations

from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUAL_PLAN_CANCEL
from .coordinator import NexusCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create the manual-plan cancel button."""
    coordinator: NexusCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([NexusManualPlanCancelButton(coordinator)])


class NexusManualPlanCancelButton(CoordinatorEntity[NexusCoordinator], ButtonEntity):
    """Cancel all manual charge/discharge plan blocks (§10.30)."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = MANUAL_PLAN_CANCEL

    def __init__(self, coordinator: NexusCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{MANUAL_PLAN_CANCEL}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name="Nexus Controller",
            manufacturer="Nexus Controller",
            model="Solis Modbus entity bridge",
        )

    async def async_press(self, **kwargs: Any) -> None:
        """Remove the manual charge and discharge blocks."""
        await self.coordinator.async_cancel_manual_plan()

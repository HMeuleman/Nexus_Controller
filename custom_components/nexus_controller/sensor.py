"""Read-only status entities for Nexus Controller."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, ENTITY_LABELS, ENTITY_PRECISION
from .coordinator import NexusCoordinator


@dataclass(frozen=True, kw_only=True)
class NexusSensorDescription(SensorEntityDescription):
    """Describe a configured input value exposed for diagnostics."""

    config_key: str


MEASUREMENT_KEYS = frozenset(
    {
        "cycles_today",
        "demand_forecast_now",
        "solar_forecast_now",
        "solar_ml_forecast_now",
        "demand_temp_forecast",
        "demand_temp_actual",
        "planned_profit",
        "planned_power_now",
    }
)

SENSORS = tuple(
    NexusSensorDescription(
        key=key,
        translation_key=translation_key,
        native_unit_of_measurement=unit,
        suggested_display_precision=ENTITY_PRECISION.get(key),
        state_class=SensorStateClass.MEASUREMENT if key in MEASUREMENT_KEYS else None,
        config_key=key,
        entity_category=EntityCategory.DIAGNOSTIC,
        has_entity_name=True,
    )
    for key, (translation_key, unit) in ENTITY_LABELS.items()
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create diagnostic sensors for selected input entities."""
    coordinator: NexusCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(NexusInputSensor(coordinator, description) for description in SENSORS)


class NexusInputSensor(CoordinatorEntity[NexusCoordinator], SensorEntity):
    """Expose the latest numeric value from a configured input entity."""

    entity_description: NexusSensorDescription
    _unrecorded_attributes = frozenset(
        {
            "slots",
            "inverter_on_since",
            "last_unavailable_at",
            "cooldown_until",
            "control_ready_at",
            "next_planned_work_at",
            "planned_wake_at",
            "maintenance_start_at",
            "measurement_max_age_s",
            "measurements",
        }
    )

    def __init__(
        self,
        coordinator: NexusCoordinator,
        description: NexusSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{description.config_key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name="Nexus Controller",
            manufacturer="Nexus Controller",
            model="Solis Modbus entity bridge",
        )

    @property
    def native_value(self) -> float | str | None:
        """Return the selected input value."""
        value = self.coordinator.data.get(self.entity_description.config_key)
        if (
            self.entity_description.config_key == "experimental_quarter_plan"
            and value == "experimental"
        ):
            return "ready"
        return value

    @property
    def extra_state_attributes(self) -> dict | None:
        """Expose planner and powersave details on their diagnostic entities."""
        if self.entity_description.config_key == "experimental_quarter_plan":
            return self.coordinator.experimental_quarter_plan
        if self.entity_description.config_key == "powersave_status":
            return self.coordinator.powersave_details
        if self.entity_description.config_key in ("demand_forecast", "heatpump_forecast"):
            return self.coordinator.demand_details
        if self.entity_description.config_key == "solar_forecast":
            return self.coordinator.solar_details
        return None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Update this entity when configured input values change."""
        self.async_write_ha_state()

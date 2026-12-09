"""Coordinator for the Nexus controller: reads inputs, plans, tracks, and (optionally) controls."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import secrets
import tarfile
import time
import traceback
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from homeassistant.components import persistent_notification
from homeassistant.components.recorder.statistics import (
    get_metadata,
    statistics_during_period,
)
from homeassistant.components.recorder.util import get_instance
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_state_report_event,
)
from homeassistant.helpers.network import get_url
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .actuator import ActuatorError, BatteryActuator
from .const import (
    CAPACITY_CORRECTION_ALPHA,
    CAPACITY_FACTOR_MAX,
    CAPACITY_FACTOR_MIN,
    CAPACITY_FACTOR_SAMPLE_MAX,
    CAPACITY_FACTOR_SAMPLE_MIN,
    CAPACITY_SAMPLE_MIN_DISCHARGE_KWH,
    CAPACITY_SAMPLE_MIN_SOC_DELTA_PCT,
    CAPACITY_SAMPLE_VERSION,
    CONF_BATTERY_CAPACITY,
    CONF_BATTERY_POWER,
    CONF_BATTERY_SOC,
    CONF_CHARGE_ENABLE,
    CONF_CHARGE_POWER,
    CONF_DEMAND_WEATHER,
    CONF_DISCHARGE_ENABLE,
    CONF_DISCHARGE_POWER,
    CONF_ELECTRICITY_PRICE,
    CONF_FUSE_LIMIT,
    CONF_GRID_POWER_L1,
    CONF_HEATPUMP_POWER,
    CONF_HOUSE_POWER,
    CONF_INVERTER_POWER,
    CONF_OUTDOOR_TEMP,
    CONF_PRICE_FORECAST,
    CONF_SOLAR_FORECAST,
    CONF_SOLAR_HOURLY_TODAY,
    CONF_SOLAR_HOURLY_TOMORROW,
    DEBUG_ENTITY_PREFIXES,
    DEBUG_HISTORY_CONF_KEYS,
    DEFAULT_BATTERY_CAPACITY_KWH,
    DEFAULT_FUSE_LIMIT_A,
    DEFAULT_SAMPLE_INTERVAL_S,
    DEMAND_EXCLUDE_KEYS,
    DOMAIN,
    EXPORT_RESERVE_SOC_PCT,
    EXPORT_TAX_AUTO_OFF_DATE,
    INPUT_SENSOR_ENTITIES,
    LEGACY_CHARGE_PRICE_BELOW,
    LEGACY_CYCLE_COST,
    LEGACY_DISCHARGE_PRICE_ABOVE,
    LEGACY_MIN_MARGIN,
    LEGACY_PHASE_HEADROOM,
    MANUAL_PLAN_SETTING_KEYS,
    MAX_BATTERY_POWER_W,
    ONE_WAY_EFFICIENCY,
    PHASE_POWER_ENTITIES,
    PID_FILTER_ALPHA,
    PID_INTEGRAL_LIMIT_WS,
    PV_POWER_ENTITIES,
    ROUND_TRIP_EFFICIENCY,
    SET_CAPACITY_CORRECTION,
    SET_CONTROL_ENABLED,
    SET_DEBUG_SNAPSHOT_HOURS,
    SET_DIRECTION_DELAY,
    SET_DISCHARGE_OFFSET,
    SET_DISCHARGE_PRICE_ABOVE,
    SET_EXPORT_INCLUDES_TAX,
    SET_MANUAL_PLAN_CHARGE_HOUR,
    SET_MANUAL_PLAN_CHARGE_MINUTE,
    SET_MANUAL_PLAN_CHARGE_QUARTERS,
    SET_MANUAL_PLAN_DISCHARGE_HOUR,
    SET_MANUAL_PLAN_DISCHARGE_MINUTE,
    SET_MANUAL_PLAN_DISCHARGE_QUARTERS,
    SET_MANUAL_PLAN_REPEAT,
    SET_MANUAL_TIMEOUT,
    SET_MAX_CHARGE_PRICE,
    SET_MIN_CONTROL_POWER,
    SET_MIN_DISCHARGE_SOC,
    SET_MIN_EARNINGS,
    SET_NOM_CHARGE_MIN_SURPLUS_W,
    SET_NOM_DISCHARGE_MIN_DEMAND_W,
    SET_PID_KD,
    SET_PID_KI,
    SET_PID_KP,
    SET_PID_START_ERROR,
    SET_PID_STOP_ERROR,
    SET_PLAN_FREEZE_QUARTERS,
    SET_PLAN_INTERVAL_S,
    SET_PLANNER_OVERRIDE,
    SET_POWERSAVE_COOLDOWN,
    SET_POWERSAVE_DURATION,
    SET_POWERSAVE_ENABLED,
    SET_POWERSAVE_INTERVAL,
    SET_POWERSAVE_LEAD,
    SET_POWERSAVE_MIN_SOC,
    SET_RESERVED_ROOM,
    SET_SOLAR_BLOCK,
    SET_SOLAR_ML_PLANNER,
    SET_TAX,
    SET_WRITEDOWN_RATE,
    SET_WRITEDOWN_SOC,
    SET_WRITEDOWN_WAIT,
    SETTING_DEFAULTS,
    STORAGE_VERSION,
)
from .control import PIDMemory, PIDTuning, simulate_closed_loop_step
from .demand import (
    HISTORY_DAYS,
    DemandHistory,
    normalize_temperature,
    parse_temperatures,
    temperature_at,
)
from .dispatch import DispatchPlan, DispatchSettings
from .net_charge import ExportSettings, NetChargeSettings
from .powersave import PowerSaveMemory, PowerSaveSettings, decide_powersave, schedule_window
from .quarter_planner import (
    current_plan_dispatch,
    forecast_quarters_with_current,
    measurement_ages_fresh,
    plan_quarters,
    slot_action,
)
from .sample_rate import SampleIntervalEstimator
from .shadow import ShadowSettings, infer_slot_hours, propose_shadow_action
from .solar import (
    daylight_hours,
    hourly_forecast_quarters,
    house_energy_kwh,
    solar_surplus_kwh,
)
from .solar_history import SolarHistory
from .tracker import BatteryTracker
from .utils import (
    calculate_phase_power_limits,
    parse_energy_kwh,
    parse_forecast_tax,
    parse_numeric_state,
    parse_price_forecast,
    sum_power_states,
    sum_pv_power_states,
)

_LOGGER = logging.getLogger(__name__)

# Reasons whose power comes from the closed loop on the measured grid power.
PID_REASONS = ("high_price_no_solar_reduce_import", "pv_surplus_reduce_export")
# Wait for the other phase sensors of the same meter telegram before acting.
PHASE_SETTLE_S = 0.5
# Gains are defined at this sample interval; faster meters get proportionally smaller steps.
GAIN_REFERENCE_INTERVAL_S = 10.0
HOLD_POWER_W = 50.0
EXPERIMENTAL_PLAN_RETRY_S = 30.0
# Replan ticks are aligned to the wall clock: every plan_interval_s seconds, ticking
# PLAN_TICK_BEFORE_END_S before each interval boundary (900 s -> :13/:28/:43/:58, i.e.
# 2 min before the quarter ends). Input changes replan immediately via _quarter_refresh_pending.
DEFAULT_PLAN_INTERVAL_S = 900.0
PLAN_TICK_BEFORE_END_S = 120.0
PLAN_INTERVAL_MIN_S = 60.0
PLAN_INTERVAL_MAX_S = 900.0


def plan_interval_s(settings: dict) -> float:
    """Replan interval from settings, clamped to [PLAN_INTERVAL_MIN_S, PLAN_INTERVAL_MAX_S]."""
    try:
        interval = float(settings.get(SET_PLAN_INTERVAL_S, DEFAULT_PLAN_INTERVAL_S))
    except (TypeError, ValueError):
        interval = DEFAULT_PLAN_INTERVAL_S
    if not math.isfinite(interval):
        interval = DEFAULT_PLAN_INTERVAL_S
    return min(max(interval, PLAN_INTERVAL_MIN_S), PLAN_INTERVAL_MAX_S)


def manual_plan_blocks(
    settings: dict[str, float | bool],
    tz_name: str | None,
    now: datetime,
    anchors: dict | None = None,
) -> tuple[list[dict], dict]:
    """The fixed manual charge/discharge blocks from the settings (§10.30).

    Each direction has at most one block: a start hour, a start minute (snapped
    to 00/15/30/45) and a number of quarters; quarters = 0 means no block. The
    candidate start is the next occurrence of that local time (today when it is
    still ahead of the current quarter, otherwise tomorrow). With the repeat
    switch on, the block recurs daily at the candidate. With it off (default)
    the block is one-shot: it is anchored to the candidate the first time it is
    seen (`anchors`, persisted by the caller) and is consumed once its window
    has passed; changing the block re-anchors it to the next candidate.

    Returns the active blocks and the anchors to persist.
    """

    timezone = dt_util.get_time_zone(tz_name) if tz_name else None
    if timezone is None:
        timezone = UTC
    repeat = bool(settings.get(SET_MANUAL_PLAN_REPEAT, False))
    # While repeating, no anchor is needed; drop stale ones.
    anchors = {} if repeat else dict(anchors or {})
    local_now = now.astimezone(timezone)
    quarter_start = local_now.replace(
        minute=local_now.minute // 15 * 15, second=0, microsecond=0
    )
    blocks: list[dict] = []
    for direction, hour_key, minute_key, quarters_key in (
        (
            "charge",
            SET_MANUAL_PLAN_CHARGE_HOUR,
            SET_MANUAL_PLAN_CHARGE_MINUTE,
            SET_MANUAL_PLAN_CHARGE_QUARTERS,
        ),
        (
            "discharge",
            SET_MANUAL_PLAN_DISCHARGE_HOUR,
            SET_MANUAL_PLAN_DISCHARGE_MINUTE,
            SET_MANUAL_PLAN_DISCHARGE_QUARTERS,
        ),
    ):
        try:
            hour = int(float(settings[hour_key]))
            minute = int(float(settings[minute_key]))
            quarters = int(float(settings[quarters_key]))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if quarters <= 0:
            anchors.pop(direction, None)
            continue
        hour = min(max(hour, 0), 23)
        minute = min(max(minute, 0), 45) // 15 * 15
        quarters = min(quarters, 96)
        candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate < quarter_start:
            candidate += timedelta(days=1)
        if repeat:
            start = candidate
        else:
            anchor = anchors.get(direction)
            if (
                isinstance(anchor, dict)
                and (anchor.get("hour"), anchor.get("minute"), anchor.get("quarters"))
                == (hour, minute, quarters)
            ):
                try:
                    start = datetime.fromisoformat(str(anchor["start"]))
                except (TypeError, ValueError):
                    start = candidate
                if start.tzinfo is None:
                    start = start.replace(tzinfo=UTC)
                if start + timedelta(minutes=15 * quarters) <= now:
                    continue  # one-shot block already ran: consumed
            else:
                start = candidate
            anchors[direction] = {
                "start": start.astimezone(UTC).isoformat(),
                "hour": hour,
                "minute": minute,
                "quarters": quarters,
            }
        blocks.append({
            "direction": direction,
            "start": start.astimezone(UTC).isoformat(),
            "quarters": quarters,
        })
    return blocks, anchors


def manual_plan_slot_overrides_from_blocks(
    blocks: list[dict], forecast: list[tuple[datetime, float, float]]
) -> dict[float, dict]:
    """Map forecast-start timestamps of manual-block quarters to fixed slot values.

    A manual charge quarter runs at max grid charge power, a manual discharge
    quarter at max discharge power as export (allowed below the export reserve,
    still bounded by the minimum SOC at execution). On overlap the charge block
    wins over the discharge block.
    """

    overrides: dict[float, dict] = {}
    # Charge is applied last so it wins over a discharge block on overlap.
    for block in sorted(blocks, key=lambda item: item["direction"] == "charge"):
        start = datetime.fromisoformat(block["start"])
        end = start + timedelta(minutes=15 * block["quarters"])
        for slot_start, _, _ in forecast:
            if not start <= slot_start < end:
                continue
            if block["direction"] == "charge":
                overrides[slot_start.timestamp()] = {
                    "power_w": -float(MAX_BATTERY_POWER_W),
                    "charge_source": "grid",
                    "discharge_mode": "none",
                    "export_below_reserve_ok": False,
                }
            else:
                overrides[slot_start.timestamp()] = {
                    "power_w": float(MAX_BATTERY_POWER_W),
                    "charge_source": "none",
                    "discharge_mode": "export",
                    "export_below_reserve_ok": True,
                }
    return overrides


def manual_plan_slot_overrides(
    settings: dict[str, float | bool],
    tz_name: str | None,
    now: datetime,
    forecast: list[tuple[datetime, float, float]],
    anchors: dict | None = None,
) -> dict[float, dict]:
    """Fixed slot values for the quarters covered by the manual blocks (§10.30)."""

    blocks, _ = manual_plan_blocks(settings, tz_name, now, anchors)
    return manual_plan_slot_overrides_from_blocks(blocks, forecast)


def _json_default(obj: object) -> str:
    """JSON fallback for debug bundles: datetimes (e.g. in forecast attributes) as ISO."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    return str(obj)


def planned_power_now(plan: object, now: datetime) -> float | None:
    """Planned power (W, + discharge / − charge) of the plan slot covering `now`."""
    slots = plan.get("slots") if isinstance(plan, dict) else None
    if not slots:
        return None
    now_ts = now.timestamp()
    for slot in slots:
        try:
            start = datetime.fromisoformat(slot["forecast_start"]).timestamp()
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if start <= now_ts < start + 900:
            try:
                return float(slot.get("power_w") or 0.0)
            except (TypeError, ValueError):
                return None
    return None
MIN_MEASUREMENT_MAX_AGE_S = 120.0


def _export_reserve_soc(minimum_soc: float, export_includes_tax: bool) -> float:
    """Apply no additional export reserve when export is paid including tax."""
    return minimum_soc if export_includes_tax else max(EXPORT_RESERVE_SOC_PCT, minimum_soc)


class NexusCoordinator(DataUpdateCoordinator[dict[str, float | str | None]]):
    """Read configured HA entities, plan the strategy, track results and optionally control."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=10),
        )
        self.entry = entry
        self.price_forecast: list[tuple[datetime, float]] = []
        self.price_forecast_taxes: dict[datetime, float] = {}
        self.experimental_quarter_plan: dict = {}
        self._quarter_commitment: dict | None = None
        self._quarter_task: asyncio.Task | None = None
        self._quarter_last_start: float | None = None
        self._quarter_next_tick: float | None = None
        self._quarter_refresh_pending = False
        self._debug_snapshot_running = False
        self._debug_snapshot_token: str | None = None
        self._planner_startup_ready = False
        self._quarter_status = "unavailable"
        self.settings: dict[str, float | bool] = self._initial_settings()
        self._capacity_factor = 1.0
        self._export_tax_auto_off_done = False
        self._slot_soc_track: dict | None = None
        self.tracker = BatteryTracker(self.effective_capacity_kwh)
        self.sample_estimator = SampleIntervalEstimator(DEFAULT_SAMPLE_INTERVAL_S)
        self._store: Store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._powersave_store: Store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.powersave"
        )
        self._demand_history = DemandHistory()
        self._demand_store: Store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.demand"
        )
        self.demand_details: dict = {
            "status": "not_configured", "diagnostic_only": True, "slots": []
        }
        self._solar_history = SolarHistory()
        self._solar_store: Store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.solar"
        )
        self.solar_details: dict = {
            "status": "not_configured", "diagnostic_only": True, "slots": []
        }
        self._solar_backfill_task: asyncio.Task | None = None
        self._solar_forecast_enabled = True
        self._demand_task: asyncio.Task | None = None
        self._demand_backfill_task: asyncio.Task | None = None
        self._demand_weather_attempt: datetime | None = None
        self._demand_weather_updated: datetime | None = None
        self._demand_temperatures: list[tuple[datetime, float]] = []
        self._demand_weather_status = "not_requested"
        started = time.monotonic()
        self._powersave_memory = PowerSaveMemory(started, started, started)
        self._powersave_saved_maintenance = started
        self._powersave_wake_pending = False
        self._powersave_owns_off = False
        self._powersave_inverter_known = False
        self._powersave_measurement_lockout = False
        self.powersave_details: dict[str, object] = {}
        self._lock = asyncio.Lock()
        self._grid_samples = 0
        self._controlled_samples = 0
        self._pid_memory = PIDMemory()
        self._actuator: BatteryActuator | None = None
        self._control_was_on = False
        self._control_status = "disabled"
        self._last_planner_input_warning_signature: tuple | None = None
        self._unsubscribers: list[CALLBACK_TYPE] = []
        self._settle_cancel: CALLBACK_TYPE | None = None
        self._manual_mode: str | None = None
        self._manual_until = 0.0
        # §10.30: anchored start of each one-shot manual block (persisted), so a
        # fired non-repeating block is recognized as consumed after its window.
        self._manual_plan_anchors: dict = {}

    def _initial_settings(self) -> dict[str, float | bool]:
        """Defaults, seeded from the pre-0.5 config options so upgrades keep their tuning."""
        settings = dict(SETTING_DEFAULTS)
        legacy = {**self.entry.data, **self.entry.options}

        def number(key: str) -> float | None:
            try:
                return float(legacy[key])
            except (KeyError, TypeError, ValueError):
                return None

        for key, legacy_key in (
            (SET_RESERVED_ROOM, LEGACY_PHASE_HEADROOM),
            (SET_MAX_CHARGE_PRICE, LEGACY_CHARGE_PRICE_BELOW),
            (SET_DISCHARGE_PRICE_ABOVE, LEGACY_DISCHARGE_PRICE_ABOVE),
        ):
            if (value := number(legacy_key)) is not None:
                settings[key] = value
        margin, wear = number(LEGACY_MIN_MARGIN), number(LEGACY_CYCLE_COST)
        if margin is not None and wear is not None:
            settings[SET_MIN_EARNINGS] = margin + wear
        return settings

    async def async_setup(self) -> None:
        """Load persisted tracker state and start listening to the grid meter."""
        stored = await self._store.async_load()
        if isinstance(stored, dict):
            self.tracker.state = BatteryTracker.state_from_dict(stored)
            if stored.get("capacity_sample_version") != CAPACITY_SAMPLE_VERSION:
                # §10.29: the sample definition changed (discharge-only, actual energy),
                # so a previously persisted factor is not comparable — reset once to 1.0
                # and do NOT re-apply the old value below.
                if self._capacity_factor != 1.0:
                    _LOGGER.info(
                        "Capacity sample definition v%s: resetting correction factor to 1.0 "
                        "(was %.4f); effective capacity %.3f kWh",
                        CAPACITY_SAMPLE_VERSION,
                        self._capacity_factor,
                        self.effective_capacity_kwh,
                    )
                self._capacity_factor = 1.0
            else:
                factor = stored.get("capacity_factor")
                if (
                    isinstance(factor, (int, float))
                    and math.isfinite(factor)
                    and CAPACITY_FACTOR_MIN <= factor <= CAPACITY_FACTOR_MAX
                ):
                    self._capacity_factor = float(factor)
            self._export_tax_auto_off_done = bool(stored.get("export_tax_auto_off_done"))
            anchors = stored.get("manual_plan_anchors")
            if isinstance(anchors, dict):
                self._manual_plan_anchors = anchors
            self.tracker.capacity_kwh = self.effective_capacity_kwh
        demand = await self._demand_store.async_load()
        if isinstance(demand, dict) and demand.get("sources") == self._demand_source_list():
            self._demand_history.restore(demand)
        self._demand_backfill_task = self.hass.async_create_task(self._async_demand_backfill())
        solar = await self._solar_store.async_load()
        if isinstance(solar, dict) and solar.get("sources") == self._solar_sources():
            self._solar_history.restore(solar)
        if self._solar_sources():
            self._solar_backfill_task = self.hass.async_create_task(
                self._async_solar_backfill()
            )
        saved = await self._powersave_store.async_load()
        now_s = time.monotonic()
        now_wall = dt_util.utcnow().timestamp()
        try:
            previous = (
                float(saved["maintenance_timestamp"]) if isinstance(saved, dict) else now_wall
            )
            if not math.isfinite(previous) or previous > now_wall:
                previous = now_wall
        except (KeyError, TypeError, ValueError, OverflowError):
            previous = now_wall
        maintenance = now_s + previous - now_wall
        self._powersave_memory = PowerSaveMemory(now_s, now_s, maintenance)
        self._powersave_saved_maintenance = maintenance
        self._powersave_store.async_delay_save(self._powersave_data, 60)
        grid_entity = self.configured_entity_id(CONF_GRID_POWER_L1)
        if grid_entity:
            self._unsubscribers.append(
                async_track_state_change_event(self.hass, [grid_entity], self._on_grid_event)
            )
            self._unsubscribers.append(
                async_track_state_report_event(self.hass, [grid_entity], self._on_grid_event)
            )
        inverter_entity = self.configured_entity_id(CONF_INVERTER_POWER)
        if inverter_entity:
            self._unsubscribers.append(
                async_track_state_change_event(
                    self.hass, [inverter_entity], self._on_inverter_power_event
                )
            )
        battery_entity = self.configured_entity_id(CONF_BATTERY_POWER)
        if battery_entity and inverter_entity:
            self._unsubscribers.append(
                async_track_state_change_event(
                    self.hass, [battery_entity], self._on_powersave_battery_event
                )
            )

    async def async_shutdown(self) -> None:
        """Hand the battery back to the inverter and persist state."""
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()
        if self._settle_cancel:
            self._settle_cancel()
        self._quarter_refresh_pending = False
        if self._quarter_task is not None and not self._quarter_task.done():
            self._quarter_task.cancel()
            try:
                await self._quarter_task
            except asyncio.CancelledError:
                pass
        for task in (self._demand_backfill_task, self._demand_task, self._solar_backfill_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if self._control_was_on:
            await self._async_release()
        await self._demand_store.async_save(self._demand_data())
        await self._solar_store.async_save(self._solar_data())
        if self.settings[SET_POWERSAVE_ENABLED] or self._powersave_wake_pending:
            await self._async_set_inverter_power(True)
        await self._powersave_store.async_save(self._powersave_data())
        await self._store.async_save(self._tracker_data())
        await super().async_shutdown()

    async def async_start_planning(self) -> None:
        """Start planning after the settings entities have been restored."""
        self._planner_startup_ready = True
        self._quarter_refresh_pending = True
        await self.async_refresh()

    @callback
    def _on_grid_event(self, event: Event) -> None:
        """Note a new grid sample and, when controlling, schedule a prompt control step."""
        if not self.sample_estimator.observe(time.monotonic()):
            return
        self._grid_samples += 1
        if (
            self.settings[SET_CONTROL_ENABLED] or self._manual_mode
        ) and self._settle_cancel is None:
            self._settle_cancel = async_call_later(self.hass, PHASE_SETTLE_S, self._on_settled)

    @callback
    def _on_settled(self, _now: datetime) -> None:
        self._settle_cancel = None
        self.hass.async_create_task(self.async_refresh())

    @callback
    def _on_inverter_power_event(self, event: Event) -> None:
        state = event.data.get("new_state")
        previous = event.data.get("old_state")
        if state is not None and previous is not None and state.state == previous.state:
            return
        now_s = time.monotonic()
        self._powersave_memory = replace(
            self._powersave_memory,
            on_since_s=now_s if state is not None and state.state == "on" else None,
        )
        if self.settings[SET_POWERSAVE_ENABLED] or self.settings[SET_CONTROL_ENABLED]:
            self.hass.async_create_task(self.async_refresh())

    @callback
    def _on_powersave_battery_event(self, event: Event) -> None:
        state = event.data.get("new_state")
        if state is None:
            return
        power = sum_power_states([(state.state, state.attributes.get("unit_of_measurement"))])
        if power is not None and power != 0:
            self._powersave_memory = replace(
                self._powersave_memory, last_activity_s=time.monotonic()
            )
        if self.settings[SET_POWERSAVE_ENABLED]:
            self.hass.async_create_task(self.async_refresh())

    def set_setting(self, key: str, value: float | bool) -> None:
        """Change a runtime setting (called by the number and switch entities)."""
        if key in (
            SET_MIN_DISCHARGE_SOC,
            SET_MIN_EARNINGS,
            SET_EXPORT_INCLUDES_TAX,
            SET_TAX,
            SET_RESERVED_ROOM,
            SET_SOLAR_ML_PLANNER,
            SET_NOM_CHARGE_MIN_SURPLUS_W,
            SET_NOM_DISCHARGE_MIN_DEMAND_W,
            SET_CAPACITY_CORRECTION,
            SET_PLAN_FREEZE_QUARTERS,
            SET_PLAN_INTERVAL_S,
            SET_MANUAL_PLAN_REPEAT,
            *MANUAL_PLAN_SETTING_KEYS,
        ) and self.settings.get(key) != value:
            self._quarter_refresh_pending = True
        self.settings[key] = value

    async def async_set_control(self, enabled: bool) -> None:
        """Turn live control on or off; turning it off releases the battery immediately."""
        self.settings[SET_CONTROL_ENABLED] = enabled
        if enabled:
            self._control_status = "enabled"
            self._pid_memory = PIDMemory()
            self._controlled_samples = self._grid_samples - 1
            await self.async_refresh()
        else:
            self._manual_mode = None
            self._quarter_refresh_pending = False
            await self._async_release()
            self._control_status = "disabled"
            await self.async_refresh()

    async def async_set_planner_override(self, enabled: bool) -> None:
        """Change the planner routing without enabling battery control."""
        was_enabled = bool(self.settings.get(SET_PLANNER_OVERRIDE, False))
        self.settings[SET_PLANNER_OVERRIDE] = enabled
        if enabled and not was_enabled:
            self._quarter_refresh_pending = True
        elif not enabled:
            self._quarter_refresh_pending = False
        self._controlled_samples = self._grid_samples - 1
        await self.async_refresh()

    async def async_set_powersave(self, enabled: bool) -> None:
        """Enable optional inverter powersave without enabling battery control."""
        entity_id = self.configured_entity_id(CONF_INVERTER_POWER)
        if enabled and (not entity_id or not entity_id.startswith("switch.")):
            raise ServiceValidationError(
                "Select an inverter power switch before enabling powersave"
            )
        self.settings[SET_POWERSAVE_ENABLED] = enabled
        self._powersave_owns_off = False
        self._powersave_measurement_lockout = False
        if not enabled:
            self._powersave_wake_pending = True
        await self.async_refresh()

    @property
    def manual_mode(self) -> str | None:
        """The active manual override ("charge" or "discharge"), if any."""
        return self._manual_mode

    async def async_set_manual(self, mode: str, enabled: bool) -> None:
        """Start or stop a time-limited maximum charge/discharge; the modes exclude each other."""
        if enabled:
            if self._manual_mode not in (None, mode):
                raise ServiceValidationError("Stop the other manual override first")
            minutes = float(self.settings[SET_MANUAL_TIMEOUT])
            self._manual_mode = mode
            self._manual_until = time.monotonic() + minutes * 60
            self._pid_memory = PIDMemory()
            self._controlled_samples = self._grid_samples - 1
        elif self._manual_mode == mode:
            await self._async_end_manual("manual_stopped")
        await self.async_refresh()

    async def _async_end_manual(self, reason: str) -> None:
        """Clear the override and hand the battery back unless automatic control is on."""
        self._manual_mode = None
        self._control_status = reason
        if not self.settings[SET_CONTROL_ENABLED]:
            await self._async_release()

    def manual_plan_blocks(self, now: datetime) -> list[dict]:
        """The fixed manual charge/discharge blocks from the settings (§10.30)."""

        tz_name = getattr(getattr(self.hass, "config", None), "time_zone", None)
        blocks, _ = manual_plan_blocks(
            self.settings, tz_name, now, self._manual_plan_anchors
        )
        return blocks

    def _manual_plan_slot_overrides(
        self, now: datetime, forecast: list[tuple[datetime, float, float]]
    ) -> dict[float, dict]:
        """Map forecast-start timestamps of manual-block quarters to fixed slot values."""

        tz_name = getattr(getattr(self.hass, "config", None), "time_zone", None)
        return manual_plan_slot_overrides(
            self.settings, tz_name, now, forecast, self._manual_plan_anchors
        )

    async def async_cancel_manual_plan(self) -> None:
        """Cancel all manual plan blocks (the cancel button, §10.30)."""

        for key in MANUAL_PLAN_SETTING_KEYS:
            self.settings[key] = SETTING_DEFAULTS[key]
        self._manual_plan_anchors = {}
        store = getattr(self, "_store", None)
        if store is not None:
            store.async_delay_save(self._tracker_data, 60)
        self._quarter_refresh_pending = True
        await self.async_refresh()

    async def _manual_command(
        self, data: dict[str, float | str | None], limits: tuple[float | None, float | None]
    ) -> tuple[DispatchPlan, str]:
        """Maximum power in the chosen direction, within the SOC and phase limits."""
        mode = self._manual_mode
        soc = data.get(CONF_BATTERY_SOC)
        if mode is None or not isinstance(soc, float) or None in limits:
            return DispatchPlan("idle", 0.0, "inputs_unavailable"), "inputs_unavailable"
        if mode == "discharge" and soc <= float(self.settings[SET_MIN_DISCHARGE_SOC]):
            await self._async_end_manual("manual_soc_limit")
            return DispatchPlan("idle", 0.0, "manual_soc_limit"), "manual_soc_limit"
        if mode == "charge" and soc >= 100.0:
            await self._async_end_manual("manual_soc_limit")
            return DispatchPlan("idle", 0.0, "manual_soc_limit"), "manual_soc_limit"
        limit = limits[1] if mode == "discharge" else limits[0]
        power = min(limit or 0.0, MAX_BATTERY_POWER_W)
        return DispatchPlan(mode, power, "manual_override"), "manual_override"  # type: ignore[arg-type]

    async def _async_update_data(self) -> dict[str, float | str | None]:
        async with self._lock:
            return await self._async_compute()

    async def _async_compute(self) -> dict[str, float | str | None]:
        """Read inputs, plan, track earnings and run the control step."""
        data: dict[str, float | str | None] = {}
        for key in INPUT_SENSOR_ENTITIES:
            entity_id = self.configured_entity_id(key)
            state = self.hass.states.get(entity_id) if entity_id else None
            if key in PHASE_POWER_ENTITIES:
                data[key] = sum_power_states(
                    [
                        (
                            state.state if state else None,
                            state.attributes.get("unit_of_measurement") if state else None,
                        )
                    ]
                )
            else:
                data[key] = parse_numeric_state(state.state if state is not None else None)
        pv_states: list[tuple[str | None, str | None]] = []
        for key in PV_POWER_ENTITIES:
            entity_id = self.configured_entity_id(key)
            if not entity_id:
                continue
            state = self.hass.states.get(entity_id)
            pv_states.append(
                (
                    state.state if state is not None else None,
                    state.attributes.get("unit_of_measurement") if state is not None else None,
                )
            )
        data[PV_POWER_ENTITIES[0]] = sum_pv_power_states(pv_states)

        phases = tuple(data.get(key) for key in PHASE_POWER_ENTITIES)
        battery_power = self._battery_power()
        # Limits come from the load without the battery; its measured effect is removed first.
        base_phases = (
            tuple(phase + battery_power / 3 for phase in phases)  # type: ignore[operator]
            if battery_power is not None and None not in phases
            else phases
        )
        limits = calculate_phase_power_limits(
            base_phases,  # type: ignore[arg-type]
            self._number(CONF_FUSE_LIMIT, DEFAULT_FUSE_LIMIT_A),
            float(self.settings[SET_RESERVED_ROOM]),
            MAX_BATTERY_POWER_W,
        )
        data["max_charge_power"] = limits[0]
        data["max_discharge_power"] = limits[1]

        now = dt_util.utcnow()
        self._maybe_auto_disable_export_tax(now)
        self._read_prices(data, now)
        self._track(data, now, phases, battery_power)
        solar_fill = self._read_solar(data, now)
        data["sample_interval"] = self.sample_estimator.interval_s
        data["discharge_threshold"] = self._discharge_threshold()

        plan = self._plan(data, now, battery_power, solar_fill)
        inverter_ready = await self._async_powersave_step(data, now, phases, battery_power, limits)
        if inverter_ready:
            await self._async_control(data, plan, phases, battery_power, limits)
        else:
            data["control_mode"] = "idle"
            data["control_power"] = 0.0
            data["control_status"] = "inverter_not_ready"
        self._schedule_experimental_quarter_plan(data, now, limits)
        self._update_demand_forecast(data, now)
        self._update_solar_forecast(data, now)
        self._store.async_delay_save(self._tracker_data, 60)
        return data

    def _demand_sources(self) -> list[str | None]:
        """Keep learned energy profiles tied to the selected measurement sources."""
        return [
            self.configured_entity_id(key)
            for key in (CONF_HOUSE_POWER, CONF_HEATPUMP_POWER, CONF_OUTDOOR_TEMP)
        ]

    def _demand_exclusions(self) -> list[str]:
        """Optional high-load sensors (e.g. EV charger) excluded from the average."""
        return [
            entity_id
            for entity_id in (
                self.configured_entity_id(key) for key in DEMAND_EXCLUDE_KEYS
            )
            if entity_id
        ]

    def _demand_source_list(self) -> list[str | None]:
        """Full source key used to invalidate persisted profiles on config changes."""
        return [*self._demand_sources(), *self._demand_exclusions()]

    def _solar_sources(self) -> list[str]:
        """Configured PV power sensors feeding the solar forecaster."""
        return [
            entity_id
            for entity_id in (
                self.configured_entity_id(key) for key in PV_POWER_ENTITIES
            )
            if entity_id
        ]

    def _solar_data(self) -> dict:
        return {**self._solar_history.as_dict(), "sources": self._solar_sources()}

    def _demand_data(self) -> dict:
        return {**self._demand_history.as_dict(), "sources": self._demand_source_list()}

    def _update_solar_forecast(self, data: dict, now: datetime) -> None:
        """Learn live PV power and publish the 24 h solar forecast (diagnostics only)."""
        data["solar_forecast"] = None
        data["solar_forecast_now"] = 0.0
        data["solar_ml_forecast_now"] = None
        source_ids = self._solar_sources()
        if not source_ids:
            self.solar_details = {"status": "not_configured", "diagnostic_only": True, "slots": []}
            return
        pv_states: list[tuple[str | None, str | None]] = []
        for entity_id in source_ids:
            state = self.hass.states.get(entity_id)
            pv_states.append(
                (
                    state.state if state is not None else None,
                    state.attributes.get("unit_of_measurement") if state is not None else None,
                )
            )
        pv_w = sum_pv_power_states(pv_states)
        timezone = dt_util.get_time_zone(self.hass.config.time_zone)
        if timezone is None:
            self.solar_details = {
                "status": "invalid_timezone", "diagnostic_only": True, "slots": []
            }
            return
        # ML hourly forecast for the current quarter, in W, independent of the
        # internal forecaster and of the planner source switch: kWh per quarter * 1000 / 0.25 h.
        ml_quarters = self._experimental_solar_quarters(now, source="ml")
        now_utc = now.astimezone(dt_util.UTC)
        quarter_start = now_utc.replace(
            minute=now_utc.minute // 15 * 15, second=0, microsecond=0
        )
        ml_quarter_kwh = ml_quarters.get(quarter_start)
        data["solar_ml_forecast_now"] = (
            round(ml_quarter_kwh * 4000, 1) if ml_quarter_kwh is not None else None
        )
        if self._solar_forecast_enabled:
            self._solar_history.observe(now, pv_w, timezone)
            self._solar_store.async_delay_save(self._solar_data, 60)
            self.solar_details = self._solar_history.forecast(now, timezone)
            slots = self.solar_details.get("slots") or []
            data["solar_forecast"] = self.solar_details.get("total_kwh")
            data["solar_forecast_now"] = (slots[0]["pv_w"] if slots else None) or 0.0
            self.solar_details.update(
                sources=source_ids,
                input_status="ok" if pv_w is not None else "inputs_unavailable",
            )
        else:
            self.solar_details = {
                "status": "no_history",
                "diagnostic_only": True,
                "slots": [],
                "sources": source_ids,
            }

    async def _async_solar_backfill(self) -> None:
        """Rebuild the solar window from recorder statistics once sources are live.

        Without PV history the forecaster is disabled (error log) instead of
        silently producing zero forecasts.
        """
        try:
            source_ids = self._solar_sources()
            if not source_ids:
                return
            timezone = dt_util.get_time_zone(self.hass.config.time_zone)
            if timezone is None:
                _LOGGER.warning("Solar history backfill skipped: unknown local timezone")
                return
            stat_ids = set(source_ids)
            try:
                registry = er.async_get(self.hass)
            except (AttributeError, TypeError):
                registry = None
            if registry is not None:
                resolved = set()
                for entity_id in stat_ids:
                    entry = registry.async_get(entity_id)
                    resolved.add(entry.entity_id if entry is not None else entity_id)
                stat_ids = resolved
            start = dt_util.utcnow() - timedelta(days=HISTORY_DAYS + 1)

            def query() -> dict[str, list[dict[str, object]]]:
                return statistics_during_period(
                    self.hass,  # type: ignore[arg-type]
                    start,
                    None,
                    stat_ids,  # type: ignore[arg-type]
                    period="5minute",
                    units=None,
                    types={"mean"},
                )

            instance = get_instance(self.hass)
            stats: dict = {}
            for attempt in range(1, 7):
                stats = await instance.async_add_executor_job(query)
                if any(stats.get(entity_id) for entity_id in stat_ids):
                    break
                if attempt < 6:
                    _LOGGER.info(
                        "Solar backfill attempt %d: no statistics yet for %s; retrying in 60 s",
                        attempt,
                        sorted(stat_ids),
                    )
                    await asyncio.sleep(60)
            meta = await instance.async_add_executor_job(
                lambda: get_metadata(self.hass, statistic_ids=stat_ids)  # type: ignore[arg-type]
            )

            def unit_of(entity_id: str) -> str:
                entry = meta.get(entity_id)
                if isinstance(entry, tuple) and len(entry) == 2:
                    entry = entry[1]
                unit = (
                    entry.get("unit_of_measurement")
                    if isinstance(entry, dict)
                    else None
                )
                return str(unit) if unit else ""

            def series(entity_id: str) -> list[tuple[datetime, float]]:
                points: list[tuple[datetime, float]] = []
                for row in stats.get(entity_id) or []:
                    value = row.get("mean")
                    if value is None:
                        continue
                    row_start = row.get("start")
                    if isinstance(row_start, datetime):
                        stamp = row_start
                    elif isinstance(row_start, (int, float)):
                        stamp = datetime.fromtimestamp(row_start, tz=dt_util.UTC)
                    else:
                        try:
                            stamp = datetime.fromisoformat(str(row_start))
                        except (TypeError, ValueError):
                            continue
                    try:
                        points.append((stamp, float(value)))
                    except (TypeError, ValueError):
                        continue
                return points

            per_sensor = {
                entity_id: [
                    (stamp, value * (1000.0 if unit_of(entity_id).casefold() == "kw" else 1.0))
                    for stamp, value in series(entity_id)
                ]
                for entity_id in stat_ids
            }
            totals: dict[datetime, float] = {}
            for points in per_sensor.values():
                for stamp, watts in points:
                    totals[stamp] = totals.get(stamp, 0.0) + watts
            merged = sorted(totals.items())
            _LOGGER.info(
                "Solar backfill: %d merged points from %s (rows per sensor: %s)",
                len(merged),
                sorted(stat_ids),
                {key: len(rows) for key, rows in per_sensor.items()},
            )
            if not merged:
                self._solar_forecast_enabled = False
                _LOGGER.error(
                    "Solar forecaster disabled: the recorder has no statistics for %s; "
                    "check state_class/unit of the PV sensors",
                    sorted(stat_ids),
                )
                return
            history = SolarHistory()
            history.backfill(merged, timezone)
            self._solar_history = history
            self._solar_forecast_enabled = True
            _LOGGER.info(
                "Solar backfill learned %d days from %d points",
                len(history.days),
                len(merged),
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:  # diagnostics only; never break the integration
            self._solar_forecast_enabled = False
            _LOGGER.warning(
                "Rebuilding solar history from recorder failed: %s\n%s",
                err,
                traceback.format_exc(),
            )

    def _update_demand_forecast(self, data: dict, now: datetime) -> None:
        """Collect optional diagnostics only, after the battery control step."""
        data["demand_forecast"] = data["heatpump_forecast"] = None
        data["demand_forecast_now"] = 0.0
        data["demand_temp_forecast"] = data["demand_temp_actual"] = None
        house_id, power_id, outdoor_id = self._demand_sources()
        weather_id = self.configured_entity_id(CONF_DEMAND_WEATHER)
        if not house_id:
            self.demand_details = {"status": "not_configured", "diagnostic_only": True, "slots": []}
            return
        house = self.hass.states.get(house_id)
        power = self.hass.states.get(power_id) if power_id else None
        house_w = sum_power_states([
            (house.state, house.attributes.get("unit_of_measurement"))
        ]) if house is not None else None
        power_w = sum_power_states([
            (power.state, power.attributes.get("unit_of_measurement"))
        ]) if power is not None else None
        excluded_w = 0.0
        for exclude_id in self._demand_exclusions():
            exclude = self.hass.states.get(exclude_id)
            if exclude is None:
                continue
            exclude_w = sum_power_states([
                (exclude.state, exclude.attributes.get("unit_of_measurement"))
            ])
            if exclude_w is not None:
                excluded_w += exclude_w
        if house_w is not None and excluded_w:
            house_w = max(0.0, house_w - excluded_w)
        outdoor = self.hass.states.get(outdoor_id) if outdoor_id else None
        weather = self.hass.states.get(weather_id) if weather_id else None
        if outdoor is not None:
            temp_c = normalize_temperature(
                outdoor.state, outdoor.attributes.get("unit_of_measurement")
            )
        elif weather is not None:
            temp_c = normalize_temperature(
                weather.attributes.get("temperature"),
                weather.attributes.get("temperature_unit"),
            )
        else:
            temp_c = None
        timezone = dt_util.get_time_zone(self.hass.config.time_zone)
        if timezone is None:
            self.demand_details = {
                "status": "invalid_timezone", "diagnostic_only": True, "slots": []
            }
            return
        self._demand_history.wp_configured = power_id is not None
        self._demand_history.observe(now, house_w, power_w, temp_c, timezone)
        self._demand_store.async_delay_save(self._demand_data, 60)
        if (
            weather_id
            and weather is not None
            and (self._demand_task is None or self._demand_task.done())
            and (
                self._demand_weather_attempt is None
                or (now - self._demand_weather_attempt).total_seconds()
                >= (60 if self._demand_weather_status == "request_failed" else 900)
            )
        ):
            self._demand_weather_attempt = now
            self._demand_task = self.hass.async_create_task(self._async_demand_weather(weather_id))
        temperatures = self._demand_temperatures
        if (
            self._demand_weather_updated is None
            or (now - self._demand_weather_updated).total_seconds() > 7200
        ):
            temperatures = []
        self.demand_details = self._demand_history.forecast(
            now, temperatures, timezone, house_only=power_id is None
        )
        self.demand_details.update(
            weather_entity=weather_id,
            weather_status=self._demand_weather_status if weather_id else "not_configured",
            weather_updated_at=(
                self._demand_weather_updated.isoformat() if self._demand_weather_updated else None
            ),
            temperature_source=outdoor_id or weather_id,
            excluded_sensors=self._demand_exclusions(),
            excluded_w=excluded_w,
            input_status=(
                "ok"
                if house_w is not None and (power_id is None or power_w is not None)
                else "inputs_unavailable"
            ),
        )
        data["demand_forecast"] = self.demand_details["household_kwh"]
        data["heatpump_forecast"] = self.demand_details["heatpump_kwh"]
        slots = self.demand_details.get("slots") or []
        # While the baseline is still learning total_w is None; show 0 so history stays usable.
        data["demand_forecast_now"] = (slots[0]["total_w"] if slots else None) or 0.0
        data["demand_temp_forecast"] = temperature_at(temperatures, now)
        data["demand_temp_actual"] = temp_c

    async def _async_demand_backfill(self) -> None:
        """Rebuild the demand window from recorder statistics once sources are live.

        Runs as a background task: during a Home Assistant start the recorder and
        the entity states are not ready yet, so the query is retried until the
        statistics appear. The result replaces the in-memory history in one step.
        """
        try:
            house_id, power_id, outdoor_id = self._demand_sources()
            exclude_ids = self._demand_exclusions()
            timezone = dt_util.get_time_zone(self.hass.config.time_zone)
            if not house_id:
                _LOGGER.info("Demand history backfill skipped: no house power sensor")
                return
            if timezone is None:
                _LOGGER.warning("Demand history backfill skipped: unknown local timezone")
                return
            stat_ids = {
                entity_id
                for entity_id in (house_id, power_id, outdoor_id, *exclude_ids)
                if entity_id
            }
            configured_ids = (house_id, power_id, outdoor_id, *exclude_ids)
            # Renamed or re-created entities leave stale ids in the stored options;
            # resolve each one through the entity registry to its current id so the
            # recorder statistics (keyed by the current id) are still found.
            try:
                registry = er.async_get(self.hass)
            except (AttributeError, TypeError):
                registry = None
            if registry is not None:
                def resolve(entity_id: str | None) -> str | None:
                    if entity_id is None:
                        return None
                    entry = registry.async_get(entity_id)
                    return entry.entity_id if entry is not None else entity_id

                house_id = resolve(house_id)
                power_id = resolve(power_id)
                outdoor_id = resolve(outdoor_id)
                exclude_ids = [resolved for e in exclude_ids if (resolved := resolve(e))]
                stat_ids = {
                    entity_id
                    for entity_id in (house_id, power_id, outdoor_id, *exclude_ids)
                    if entity_id
                }
            start = dt_util.utcnow() - timedelta(days=HISTORY_DAYS + 1)

            def query() -> dict[str, list[dict[str, object]]]:
                return statistics_during_period(
                    self.hass,  # type: ignore[arg-type]
                    start,
                    None,
                    stat_ids,  # type: ignore[arg-type]
                    period="5minute",
                    units=None,
                    types={"mean"},
                )

            def metadata() -> dict[str, tuple[int, dict]]:
                return get_metadata(self.hass, statistic_ids=stat_ids)  # type: ignore[arg-type]

            instance = get_instance(self.hass)
            stats: dict = {}
            for attempt in range(1, 7):
                for _ in range(12):
                    states = [self.hass.states.get(entity_id) for entity_id in stat_ids]
                    if all(
                        state is not None
                        and state.state not in ("unknown", "unavailable")
                        for state in states
                    ):
                        break
                    await asyncio.sleep(5)
                stats = await instance.async_add_executor_job(query)
                _LOGGER.info(
                    "Demand backfill query: configured=%s resolved=%s "
                    "start=%s rows=%s",
                    configured_ids,
                    (house_id, power_id, outdoor_id),
                    start.isoformat(),
                    {key: len(rows) for key, rows in (stats or {}).items()} or "empty",
                )
                if stats.get(house_id):
                    break
                if attempt < 6:
                    _LOGGER.info(
                        "Demand backfill attempt %d: no statistics yet for %s; retrying in 60 s",
                        attempt,
                        house_id,
                    )
                    await asyncio.sleep(60)
            if not stats.get(house_id):
                _LOGGER.warning(
                    "Demand history backfill gave up: recorder has no statistics for %s",
                    house_id,
                )
                return

            meta = await instance.async_add_executor_job(metadata)
            missing = [
                entity_id
                for entity_id in sorted(stat_ids)
                if entity_id not in meta
            ]
            if missing:
                _LOGGER.warning(
                    "Demand history backfill: the recorder keeps no mean statistics for %s; "
                    "until their statistics are repaired (unit and state_class on the entity), "
                    "these inputs cannot be learned",
                    ", ".join(missing),
                )

            def unit_of(entity_id: str) -> str:
                entry = meta.get(entity_id)
                if isinstance(entry, tuple) and len(entry) == 2:
                    entry = entry[1]
                unit = (
                    entry.get("unit_of_measurement")
                    if isinstance(entry, dict)
                    else None
                )
                return str(unit) if unit else ""

            def series(entity_id: str) -> list[tuple[datetime, float]]:
                rows = stats.get(entity_id) or []
                points = []
                for row in rows:
                    value = row.get("mean")
                    if value is None:
                        continue
                    row_start = row.get("start")
                    if isinstance(row_start, datetime):
                        stamp = row_start
                    elif isinstance(row_start, (int, float)):
                        # recorder statistics store start_ts as an epoch float
                        stamp = datetime.fromtimestamp(row_start, tz=dt_util.UTC)
                    else:
                        try:
                            stamp = datetime.fromisoformat(str(row_start))
                        except (TypeError, ValueError):
                            continue
                    try:
                        points.append((stamp, float(value)))
                    except (TypeError, ValueError):
                        continue
                return points

            factors = {
                entity_id: 1000.0 if unit_of(entity_id).casefold() == "kw" else 1.0
                for entity_id in stat_ids
            }
            _LOGGER.info(
                "Demand backfill inputs: units=%s factors=%s series_lengths=%s",
                {entity_id: unit_of(entity_id) for entity_id in sorted(stat_ids)},
                factors,
                (
                    len(stats.get(house_id) or []),
                    len(stats.get(power_id) or []) if power_id else 0,
                    len(stats.get(outdoor_id) or []) if outdoor_id else 0,
                ),
            )
            house_series = series(house_id)
            wp_series = series(power_id) if power_id else []
            excluded_by_stamp: dict[datetime, float] = {}
            for exclude_id in exclude_ids:
                for stamp, value in series(exclude_id):
                    excluded_by_stamp[stamp] = (
                        excluded_by_stamp.get(stamp, 0.0) + value * factors[exclude_id]
                    )
            temp: list[tuple[datetime, float]] = []
            if outdoor_id:
                unit = unit_of(outdoor_id).casefold()
                if unit in ("°c", "°f"):
                    for stamp, value in series(outdoor_id):
                        temp.append(
                            (stamp, (value - 32) / 1.8 if unit == "°f" else value)
                        )
                else:
                    _LOGGER.warning(
                        "Outdoor temperature sensor %s has unsupported statistics unit %s; "
                        "temperature correction is skipped",
                        outdoor_id,
                        unit_of(outdoor_id),
                    )
            history = DemandHistory()
            history.wp_configured = power_id is not None
            history.backfill(
                [
                    (
                        stamp,
                        max(
                            0.0,
                            value * factors[house_id]
                            - excluded_by_stamp.get(stamp, 0.0),
                        ),
                    )
                    for stamp, value in house_series
                ],
                [(stamp, value * factors[power_id]) for stamp, value in wp_series],
                temp,
                timezone,
            )
            history.rejected_quarters += self._demand_history.rejected_quarters
            self._demand_history = history
            _LOGGER.info(
                "Demand backfill: %d house, %d heat-pump, %d temperature points; "
                "learned %d house days, %d heat-pump days, %d rejected quarters"
                " (last reject: %s)",
                len(house_series),
                len(wp_series),
                len(temp),
                len(history.days),
                len(history.wp_days),
                history.rejected_quarters,
                history.flush_reject_reason,
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:  # diagnostics only; never break the integration
            _LOGGER.warning(
                "Rebuilding demand history from recorder failed: %s\n%s",
                err,
                traceback.format_exc(),
            )

    async def _async_demand_weather(self, weather_id: str) -> None:
        """Fetch forecasts without blocking or issuing any battery service calls."""
        try:
            response = await asyncio.wait_for(
                self.hass.services.async_call(
                    "weather", "get_forecasts", {"entity_id": weather_id, "type": "hourly"},
                    blocking=True, return_response=True,
                ),
                timeout=15,
            )
            state = self.hass.states.get(weather_id)
            unit = state.attributes.get("temperature_unit") if state is not None else None
            rows = (
                response.get(weather_id, {}).get("forecast") if isinstance(response, dict) else None
            )
            points = parse_temperatures(rows, unit)
            if not points:
                self._demand_weather_status = "forecast_unavailable"
                return
            now = dt_util.utcnow()
            if state is not None and points[0][0] > now:
                current = parse_temperatures(
                    [{
                        "datetime": now.isoformat(),
                        "temperature": state.attributes.get("temperature"),
                    }],
                    unit,
                )
                points = current + points
            self._demand_temperatures = points
            self._demand_weather_updated = now
            self._demand_weather_status = "ok"
        except Exception as err:
            self._demand_weather_status = "request_failed"
            _LOGGER.warning("Diagnostic demand weather request failed for %s: %s", weather_id, err)

    async def async_debug_snapshot(self) -> str | None:
        """Fetch the last N hours of recorder history and write one downloadable bundle (§10.22).

        Writes a single fixed-name ``www/nexus_controller_debug/nexus_controller_debug.tgz``
        (served at ``/local/nexus_controller_debug/nexus_controller_debug.tgz``, overwritten
        on every click) containing ``history_raw.json`` / ``forecast_now.json`` /
        ``states.json`` in the trace format used by ``sim/planner_replay.py`` and
        ``sim/plan_interval_replay.py``, plus a per-quarter ``quarters.csv`` and a README;
        the extracted files are also kept in ``latest/`` next to it. Raises a persistent
        notification with a direct download link to the tgz. Returns the link, or None on
        failure.
        """
        from homeassistant.components.recorder.history import get_significant_states

        hours = float(self.settings.get(SET_DEBUG_SNAPSHOT_HOURS, 48) or 48)
        hours = min(max(hours, 1.0), 336.0)
        self._debug_snapshot_running = True
        try:
            now = dt_util.utcnow()
            start = now - timedelta(hours=hours)
            entity_ids = {
                eid
                for key in DEBUG_HISTORY_CONF_KEYS
                if (eid := self.configured_entity_id(key))
            }
            entity_ids.update(
                eid
                for eid in self.hass.states.async_entity_ids()
                if eid.startswith(DEBUG_ENTITY_PREFIXES)
            )
            series: dict[str, list] = {}
            try:
                instance = get_instance(self.hass)
                states = await instance.async_add_executor_job(
                    partial(
                        get_significant_states,
                        self.hass,
                        start,
                        now,
                        entity_ids,
                        None,
                        True,
                        True,
                    )
                )
                for eid, state_list in states.items():
                    series[eid] = [[s.last_updated.isoformat(), s.state] for s in state_list]
            except Exception as err:
                _LOGGER.warning("Debug snapshot: history fetch failed: %s", err)
                series = {}
    
            # Current states (live attributes included — the recorder strips those from history).
            current: dict[str, dict] = {}
            for eid in sorted(entity_ids):
                state = self.hass.states.get(eid)
                if state is not None:
                    current[eid] = {"state": state.state, "attributes": dict(state.attributes)}
            # Price forecast attribute (from the configured forecast/price entity, or the
            # longest 'forecast' attribute found on any entity).
            forecast = None
            for key in (CONF_PRICE_FORECAST, CONF_ELECTRICITY_PRICE):
                eid = self.configured_entity_id(key)
                state = self.hass.states.get(eid) if eid else None
                attr = state.attributes.get("forecast") if state is not None else None
                if isinstance(attr, list) and (forecast is None or len(attr) > len(forecast)):
                    forecast = attr
            if forecast is None:
                for eid in self.hass.states.async_entity_ids():
                    state = self.hass.states.get(eid)
                    attr = state.attributes.get("forecast") if state is not None else None
                    if isinstance(attr, list) and (forecast is None or len(attr) > len(forecast)):
                        forecast = attr
    
            plan = getattr(self, "experimental_quarter_plan", {})
            states_doc = dict(current)
            states_doc["settings"] = {
                eid: entry["state"]
                for eid, entry in current.items()
                if eid.startswith(DEBUG_ENTITY_PREFIXES[1:])
            }
            states_doc["plan_meta"] = (
                {k: v for k, v in plan.items() if k != "slots"} if isinstance(plan, dict) else {}
            )
    
            # Per-quarter CSV for quick graphing in a spreadsheet.
            def _series(eid: str | None) -> list:
                return series.get(eid or "", [])
    
            def _last_before(rows: list, t: datetime) -> str | None:
                value = None
                for ts, state in rows:
                    if datetime.fromisoformat(ts) > t:
                        break
                    value = state
                return value
    
            def _mean(rows: list, q0: datetime, q1: datetime) -> float | None:
                pts = [
                    (datetime.fromisoformat(ts), float(s))
                    for ts, s in rows
                    if q0 <= datetime.fromisoformat(ts) < q1
                ]
                pts = [p for p in pts if math.isfinite(p[1])]
                return sum(p[1] for p in pts) / len(pts) if pts else None

            def _batt_avg(rows: list, q0: datetime, q1: datetime) -> str:
                value = _mean(rows, q0, q1)
                return f"{value:.1f}" if value is not None else ""
    
            price_eid = self.configured_entity_id(CONF_ELECTRICITY_PRICE)
            soc_eid = self.configured_entity_id(CONF_BATTERY_SOC)
            batt_eid = self.configured_entity_id(CONF_BATTERY_POWER)
            ctrl_power_eid = next(
                (eid for eid in entity_ids if "sturing_vermogen" in eid), None
            )
            ctrl_mode_eid = next((eid for eid in entity_ids if "sturing_modus" in eid), None)
            csv_lines = ["quarter_start,price,soc,battery_w_avg,control_mode,control_power"]
            q = start.replace(minute=start.minute - start.minute % 15, second=0, microsecond=0)
            while q < now:
                q1 = q + timedelta(minutes=15)
                row = [
                    q.isoformat(),
                    _last_before(_series(price_eid), q1) or "",
                    _last_before(_series(soc_eid), q1) or "",
                    _batt_avg(_series(batt_eid), q, q1),
                    _last_before(_series(ctrl_mode_eid), q1) or "",
                    _last_before(_series(ctrl_power_eid), q1) or "",
                ]
                csv_lines.append(",".join(row))
                q = q1
    
            # One fixed-name artifact, overwritten on every click: no per-timestamp
            # directories to clean up. The tgz is the download; latest/ keeps the
            # extracted files so the sim tools can use --trace directly.
            base = Path(self.hass.config.path("www", "nexus_controller_debug"))
            latest = base / "latest"
            tgz_path = base / "nexus_controller_debug.tgz"
            # Per-snapshot random token for the unauthenticated download view (§10.25);
            # rotated on every snapshot, so the previous link stops working.
            self._debug_snapshot_token = secrets.token_hex(16)
            try:
                base_url = get_url(self.hass, prefer_external=True)
            except Exception:
                base_url = ""
            link = (
                f"{base_url}/api/nexus_controller/debug_snapshot"
                f"?token={self._debug_snapshot_token}"
            )

            def _write() -> None:
                latest.mkdir(parents=True, exist_ok=True)
                (latest / "history_raw.json").write_text(
                    json.dumps(
                        {"start": start.isoformat(), "now": now.isoformat(), "series": series},
                        default=_json_default,
                    )
                )
                (latest / "forecast_now.json").write_text(
                    json.dumps({"forecast": forecast}, default=_json_default)
                )
                (latest / "states.json").write_text(json.dumps(states_doc, default=_json_default))
                (latest / "quarters.csv").write_text("\n".join(csv_lines) + "\n")
                replay_cmd = (
                    "python sim/plan_interval_replay.py --trace <this dir> "
                    "--hours 48 --intervals 300 600 900"
                )
                (latest / "README.txt").write_text(
                    "Nexus Controller debug snapshot\n"
                    f"window: {start.isoformat()} .. {now.isoformat()} ({hours:.0f} h)\n\n"
                    "Extract this tgz to a directory; it contains:\n"
                    "history_raw.json / forecast_now.json / states.json (sim trace):\n"
                    "  python sim/planner_replay.py --trace <extracted dir> --hours 48\n"
                    f"  {replay_cmd}\n"
                    "quarters.csv: per-quarter price, SOC, avg battery W, control.\n"
                )
                with tarfile.open(tgz_path, "w:gz") as tar:
                    for member in sorted(latest.iterdir()):
                        tar.add(member, arcname=member.name)

            await self.hass.async_add_executor_job(_write)
            # §10.27: offer the download as bare absolute URLs (auto-linkified by the
            # frontend/app and copyable in clients that do not render markdown) next to
            # a markdown link. Primary: the token-gated view, which sends
            # Content-Disposition: attachment. Fallback: the plain /local/ file — the
            # standard HA download path (HA serves /config/www at /local/...).
            local_link = (
                f"{base_url}/local/nexus_controller_debug/nexus_controller_debug.tgz"
            )
            message = (
                f"Debug-snapshot van de afgelopen {hours:.0f} uur klaar — één tgz met "
                "history_raw.json, forecast_now.json, states.json, quarters.csv, "
                f"README.txt.\n"
                f"[Debug-snapshot downloaden (tgz)]({link})\n"
                f"Link: {link}\n"
                f"Of direct via /local: {local_link}"
            )
            persistent_notification.async_create(
                self.hass,
                message,
                title="Nexus Controller debug-snapshot",
                notification_id=f"{DOMAIN}_debug_snapshot",
            )
            _LOGGER.info("Debug snapshot written to %s (%d entities)", tgz_path, len(series))
            return link
        except Exception:
            # Never let a snapshot failure surface as a websocket service error.
            _LOGGER.exception("Debug snapshot failed")
            persistent_notification.async_create(
                self.hass,
                "Debug-snapshot mislukt — zie de Home Assistant log voor de fout.",
                title="Nexus Controller debug-snapshot",
                notification_id=f"{DOMAIN}_debug_snapshot_failed",
            )
            return None
        finally:
            self._debug_snapshot_running = False

    def _schedule_experimental_quarter_plan(
        self,
        data: dict[str, float | str | None],
        now: datetime,
        limits: tuple[float | None, float | None],
    ) -> None:
        """Schedule diagnostic planning without delaying battery control."""
        data["experimental_quarter_plan"] = self._quarter_status
        plan = getattr(self, "experimental_quarter_plan", None)
        data["planned_profit"] = (
            plan.get("estimated_profit_eur") if isinstance(plan, dict) else None
        )
        data["planned_power_now"] = planned_power_now(
            getattr(self, "experimental_quarter_plan", {}), now
        )
        if not getattr(self, "_planner_startup_ready", True):
            return
        if (
            bool(getattr(self, "settings", {}).get(SET_POWERSAVE_ENABLED))
            and self.configured_entity_id(CONF_INVERTER_POWER)
            and not getattr(self, "_powersave_inverter_known", False)
        ):
            # Powersave is enabled: block planning until the inverter power state is read.
            return
        started = time.monotonic()
        if self._quarter_task is not None and not self._quarter_task.done():
            return
        pending = bool(getattr(self, "_quarter_refresh_pending", False))
        interval = plan_interval_s(getattr(self, "settings", {}) or {})
        # Wall-clock aligned ticks: every `interval` s, PLAN_TICK_BEFORE_END_S before
        # each interval boundary (900 s -> :13/:28/:43/:58 = 2 min before quarter end).
        phase = (interval - PLAN_TICK_BEFORE_END_S) % interval
        now_ts = now.timestamp()
        next_tick = (math.floor((now_ts - phase) / interval) + 1) * interval + phase
        if not pending:
            if self._quarter_status != "experimental":
                # No plan yet: retry quickly instead of waiting for the next tick.
                if (
                    self._quarter_last_start is not None
                    and started - self._quarter_last_start < EXPERIMENTAL_PLAN_RETRY_S
                ):
                    return
            elif (
                getattr(self, "_quarter_next_tick", None) is not None
                and now_ts < self._quarter_next_tick
            ):
                return
        self._quarter_refresh_pending = False
        self._quarter_last_start = started
        self._quarter_next_tick = next_tick
        self._quarter_task = self.hass.async_create_task(
            self._async_run_experimental_quarter_plan(data.copy(), now, limits)
        )

        def refresh_when_done(task: asyncio.Task) -> None:
            if not task.cancelled() and getattr(self, "_quarter_refresh_pending", False):
                self.hass.async_create_task(self.async_refresh())

        self._quarter_task.add_done_callback(refresh_when_done)

    async def _async_run_experimental_quarter_plan(
        self,
        data: dict[str, float | str | None],
        now: datetime,
        limits: tuple[float | None, float | None],
    ) -> None:
        """Update the diagnostic snapshot independently of the control cycle."""
        try:
            await self._async_experimental_quarter_plan(data, now, limits)
        except Exception:
            self.experimental_quarter_plan = {}
            self._quarter_status = "unavailable"
            _LOGGER.exception("Experimental quarter plan failed")
        else:
            self._quarter_status = str(data.get("experimental_quarter_plan", "unavailable"))
            if self._quarter_status != "experimental":
                self.experimental_quarter_plan = {}
        if getattr(self, "data", None) is not None and getattr(self, "last_update_success", True):
            self.async_set_updated_data(
                {**self.data, "experimental_quarter_plan": self._quarter_status}
            )

    async def _async_experimental_quarter_plan(
        self,
        data: dict[str, float | str | None],
        now: datetime,
        limits: tuple[float | None, float | None],
    ) -> None:
        """Publish an offline grid-cycle estimate, independent of battery control."""
        data["experimental_quarter_plan"] = "unavailable"
        data["planned_profit"] = None
        data["planned_power_now"] = None
        forecast = forecast_quarters_with_current(self.price_forecast, now)
        soc = data.get(CONF_BATTERY_SOC)
        minimum_soc = float(self.settings[SET_MIN_DISCHARGE_SOC])
        if (
            not forecast
            or not isinstance(soc, (int, float))
        ):
            return
        # A committed quarter that has just ended feeds the auto capacity correction.
        self._update_capacity_factor(float(soc), forecast[0][0])
        tax = 0.0 if self.settings[SET_EXPORT_INCLUDES_TAX] else data.get("tax_used")
        if not isinstance(tax, (int, float)) or tax < 0:
            return
        forecast_taxes = [
            0.0
            if self.settings[SET_EXPORT_INCLUDES_TAX]
            else self.price_forecast_taxes.get(start, float(self.settings[SET_TAX]))
            for start, _, _ in forecast
        ]
        solar_source = self._planner_solar_source()
        solar_quarters = self._experimental_solar_quarters(now, solar_source)
        # Per-slot predicted house demand (incl. heatpump), aligned to the price quarters.
        demand_details = getattr(self, "demand_details", None) or {}
        demand_map = {}
        for demand_slot in demand_details.get("slots") or []:
            try:
                demand_map[datetime.fromisoformat(demand_slot["start"]).astimezone(UTC)] = (
                    demand_slot.get("total_w")
                )
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        house_forecast_w = [
            demand_map.get(start.astimezone(UTC)) for start, _, _ in forecast
        ]
        # The planner works per slot on this demand forecast; a None entry means the
        # prediction is unknown for that slot and the NOM gates stay off there.
        planner_house_w = house_forecast_w
        min_control_w = float(self.settings.get(SET_MIN_CONTROL_POWER, 0.0))
        nom_charge_min = max(
            float(self.settings.get(SET_NOM_CHARGE_MIN_SURPLUS_W, 0.0)), min_control_w
        )
        nom_discharge_min = max(
            float(self.settings.get(SET_NOM_DISCHARGE_MIN_DEMAND_W, 0.0)), min_control_w
        )
        solar_values = [
            solar_quarters[start] * duration / 0.25 if start in solar_quarters else None
            for start, _, duration in forecast
        ]
        solar_complete = all(value is not None for value in solar_values)
        solar_input = (
            [value for value in solar_values if value is not None] if solar_complete else None
        )
        min_earnings = float(self.settings[SET_MIN_EARNINGS])
        stored_value = self.tracker.state.stored_value
        export_reserve = _export_reserve_soc(
            minimum_soc, bool(self.settings[SET_EXPORT_INCLUDES_TAX])
        )
        # Freeze window: the next SET_PLAN_FREEZE_QUARTERS quarters keep the discharge
        # actions of the previous plan instead of being replanned from scratch (before,
        # only the running quarter was committed). A discharge is backed by energy
        # already stored, so it stays valid; charge and idle slots end the frozen
        # prefix — a charge block's size depends on the actual SOC at that time, which
        # manual actions change. NOM blocks (nom charge/discharge) also end the prefix:
        # their solar/demand predictions vary between replans.
        freeze_quarters = int(self.settings.get(SET_PLAN_FREEZE_QUARTERS, 1) or 0)
        # 0 means "only the running quarter is committed" (the old behavior).
        freeze_quarters = min(max(freeze_quarters, 1), 48)
        previous_plan = getattr(self, "experimental_quarter_plan", {})
        previous_earnings = previous_plan.get("minimum_earnings_eur_kwh")
        if (
            freeze_quarters > 1
            and previous_earnings is not None
            and float(previous_earnings) != min_earnings
        ):
            # Frozen blocks were planned under the old minimum earnings: keep only
            # the running quarter, as before.
            freeze_quarters = 1
        candidates = list(previous_plan.get("slots", []))
        commitment = getattr(self, "_quarter_commitment", None)
        if commitment is not None:
            candidates.append(commitment)
        by_start: dict[float, dict] = {}
        for slot in candidates:
            try:
                start = datetime.fromisoformat(slot["forecast_start"])
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            by_start.setdefault(start.timestamp(), slot)
        frozen: list[dict] = []
        if forecast[0][0] <= now:
            for index in range(min(freeze_quarters, len(forecast))):
                slot = by_start.get(forecast[index][0].timestamp())
                if slot is None:
                    break
                if (
                    slot.get("price_eur_kwh") != forecast[index][1]
                    or slot.get("export_tax_eur_kwh") != forecast_taxes[index]
                ):
                    # The quotes changed since the slot was planned (price or tax
                    # mode, e.g. the export-tax switch): drop this and all later
                    # frozen slots and replan from here instead of staying stale.
                    # _planner_action re-validates the quotes at execution time.
                    break
                if (
                    index > 0
                    and (
                        slot.get("charge_source") == "solar"
                        or slot.get("discharge_mode") == "nom"
                        or float(slot.get("power_w") or 0.0) <= 0.0
                    )
                ):
                    # Beyond the running quarter only discharge is frozen: charge and
                    # idle slots stay replannable (a charge block depends on the actual
                    # SOC, which manual actions change), and NOM blocks stay replannable
                    # because their solar/demand predictions vary between replans.
                    break
                frozen.append(slot.copy())
        active = frozen[0] if frozen else None
        self._quarter_commitment = active.copy() if active is not None else None
        initial_soc = float(soc)
        frozen_slots: list[dict] = []
        for index, slot in enumerate(frozen):
            power = float(slot["power_w"])
            duration = forecast[index][2]
            if power > 0:
                if limits[1] is None or not math.isfinite(limits[1]) or limits[1] < 0:
                    return
                capped = min(power, limits[1])
                if slot.get("discharge_mode") == "nom":
                    solar_power = (solar_values[index] or 0.0) * 1000 / duration
                    capped = min(capped, max(0.0, (house_forecast_w[index] or 0.0) - solar_power))
                reserve = (
                    export_reserve
                    if slot.get("discharge_mode") == "export"
                    and not slot.get("export_below_reserve_ok")
                    else minimum_soc
                )
                if initial_soc > reserve:
                    initial_soc = max(
                        reserve,
                        initial_soc - capped * duration / 1000 / ONE_WAY_EFFICIENCY
                        / self.effective_capacity_kwh * 100,
                    )
            elif power < 0:
                if limits[0] is None or not math.isfinite(limits[0]) or limits[0] < 0:
                    return
                capped = min(-power, limits[0])
                if slot.get("charge_source") == "solar":
                    solar_power = (solar_values[index] or 0.0) * 1000 / duration
                    capped = min(capped, max(0.0, solar_power - (house_forecast_w[index] or 0.0)))
                initial_soc = min(
                    100.0,
                    initial_soc + capped * duration / 1000 * ONE_WAY_EFFICIENCY
                    / self.effective_capacity_kwh * 100,
                )
            frozen_slots.append({
                "start": max(forecast[index][0], now).isoformat(),
                "forecast_start": forecast[index][0].isoformat(),
                "duration_hours": duration,
                "price_eur_kwh": forecast[index][1],
                "export_tax_eur_kwh": forecast_taxes[index],
                "power_w": round(power, 1),
                "charge_source": str(slot.get("charge_source") or "none"),
                "soc_pct": round(initial_soc, 2),
                "discharge_mode": slot.get("discharge_mode"),
            })
        frozen_ids = {id(slot) for slot in frozen_slots}
        planning_forecast = forecast[len(frozen):]
        planning_taxes = forecast_taxes[len(frozen):]
        planning_solar = solar_input[len(frozen):] if solar_input is not None else None
        try:
            result = await self.hass.async_add_executor_job(
                lambda: plan_quarters(
                    [price for _, price, _ in planning_forecast],
                    capacity_kwh=self.effective_capacity_kwh,
                    initial_soc_pct=initial_soc,
                    min_soc_pct=minimum_soc,
                    max_power_w=MAX_BATTERY_POWER_W,
                    efficiency=ONE_WAY_EFFICIENCY,
                    min_profit_eur_per_kwh=min_earnings,
                    export_tax_eur_per_kwh=tax,
                    initial_value_eur_per_kwh=stored_value,
                    export_taxes_eur_per_kwh=planning_taxes,
                    solar_kwh=planning_solar,
                    durations_hours=[duration for _, _, duration in planning_forecast],
                    export_reserve_soc_pct=export_reserve,
                    house_forecast_w=(
                        planner_house_w[len(frozen):]
                        if planner_house_w is not None
                        else planner_house_w
                    ),
                    nom_charge_min_surplus_w=nom_charge_min,
                    nom_discharge_min_demand_w=nom_discharge_min,
                )
            )
        except ValueError:
            return
        except Exception:
            _LOGGER.exception("Experimental quarter plan failed")
            return
        # §10.30: fixed manual blocks override whatever the planner chose for their
        # quarters — the planner never interferes with a manual block.
        tz_name = getattr(getattr(self.hass, "config", None), "time_zone", None)
        previous_anchors = getattr(self, "_manual_plan_anchors", None) or {}
        manual_blocks, updated_anchors = manual_plan_blocks(
            self.settings, tz_name, now, previous_anchors
        )
        if updated_anchors != previous_anchors:
            self._manual_plan_anchors = updated_anchors
            store = getattr(self, "_store", None)
            if store is not None:
                store.async_delay_save(self._tracker_data, 60)
        manual_overrides = manual_plan_slot_overrides_from_blocks(manual_blocks, forecast)
        slots = [
            *frozen_slots,
            *[
                {
                    "start": max(start, now).isoformat(),
                    "forecast_start": start.isoformat(),
                    "duration_hours": duration,
                    "price_eur_kwh": price,
                    "export_tax_eur_kwh": slot_tax,
                    "power_w": round(power, 1),
                    "charge_source": source,
                    "soc_pct": round(predicted_soc, 2),
                }
                for (start, price, duration), slot_tax, power, source, predicted_soc in zip(
                    planning_forecast, planning_taxes, result.power_w,
                    result.charge_source, result.soc_pct, strict=True,
                )
            ],
        ]
        manual_ids: set[int] = set()
        for slot in slots:
            try:
                slot_start = datetime.fromisoformat(slot["forecast_start"]).timestamp()
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            override = manual_overrides.get(slot_start)
            if override is not None:
                slot.update(override)
                slot["power_w"] = round(float(override["power_w"]), 1)
                manual_ids.add(id(slot))
        if manual_ids:
            # Recompute the predicted SOC trajectory over the overridden powers.
            stored_kwh = self.effective_capacity_kwh * float(slots[0]["soc_pct"]) / 100
            for slot in slots:
                power = float(slot["power_w"])
                duration = float(slot["duration_hours"])
                if power < 0:
                    stored_kwh += -power * ONE_WAY_EFFICIENCY * duration / 1000
                elif power > 0:
                    stored_kwh -= power / ONE_WAY_EFFICIENCY * duration / 1000
                stored_kwh = min(max(stored_kwh, 0.0), self.effective_capacity_kwh)
                slot["soc_pct"] = round(stored_kwh / self.effective_capacity_kwh * 100, 2)
        self.experimental_quarter_plan = {
            "generated_at": now.isoformat(),
            "minimum_earnings_eur_kwh": min_earnings,
            "estimated_profit_eur": round(result.profit_eur, 4),
            "export_tax_eur_kwh": tax,
            "efficiency_model": "fixed 97% per charge and discharge",
            "planning_power_limit_w": MAX_BATTERY_POWER_W,
            "solar_included": solar_complete,
            "solar_source": solar_source,
            "nom_charge_min_surplus_w": round(nom_charge_min, 1),
            "nom_discharge_min_demand_w": round(nom_discharge_min, 1),
            "planner_strategy": result.strategy,
            "plan_freeze_quarters": freeze_quarters,
            "export_below_reserve_floor_eur_kwh": (
                round(result.export_floor_eur_per_kwh, 4)
                if result.export_floor_eur_per_kwh is not None
                else None
            ),
            "battery_capacity_kwh": round(self.battery_capacity_kwh, 4),
            "capacity_correction_factor": (
                round(getattr(self, "_capacity_factor", 1.0), 4)
                if self.settings.get(SET_CAPACITY_CORRECTION, True)
                else None
            ),
            "effective_capacity_kwh": round(self.effective_capacity_kwh, 4),
            "limitations": (
                "Best of DP contiguous cycles and peak-first search (max 3 peaks); bounded "
                "inventory levels; per-slot predicted house demand with NOM gated off where "
                "the prediction is missing; solar omitted unless forecast is complete; "
                "missing forecast tax uses fallback; estimated profit excludes any retained "
                "frozen slots; discharge slots within the freeze window are kept from the "
                "previous plan (charge/idle/NOM stay replannable); charge blocks are "
                "front-loaded (§10.28: up to 0.01 EUR/kWh accepted loss for earlier, "
                "max-power charging); future phase limits (DLB) may reduce actual power"
            ),
            "manual_plan_blocks": manual_blocks,
            "slots": slots,
        }
        export_floor = result.export_floor_eur_per_kwh
        for slot, solar, house_w_slot in zip(
            self.experimental_quarter_plan["slots"], solar_values, house_forecast_w, strict=True
        ):
            # Price-aware export below the reserve (docs/planner.md §10.16): the slot
            # may be dispatched as export below the reserve when its net sale price
            # still clears the planner's floor (stored value + min earnings).
            slot["export_below_reserve_ok"] = bool(
                export_floor is not None
                and float(slot["price_eur_kwh"]) - float(slot["export_tax_eur_kwh"]) + 1e-9
                >= export_floor
            )
            slot["solar_forecast_kwh"] = solar
            slot["demand_forecast_w"] = house_w_slot
            solar_w_slot = solar * 1000 / slot["duration_hours"] if solar is not None else None
            slot["surplus_forecast_w"] = (
                round(solar_w_slot - house_w_slot, 1)
                if solar_w_slot is not None and house_w_slot is not None
                else None
            )
            # A missing demand prediction for the slot blocks NOM discharge (demand_slot 0).
            demand_slot = max(0.0, (house_w_slot or 0.0) - (solar_w_slot or 0.0))
            if id(slot) not in frozen_ids and id(slot) not in manual_ids:
                slot["discharge_mode"] = (
                    "nom"
                    if 0 < slot["power_w"] <= demand_slot and demand_slot > nom_discharge_min
                    else "export"
                    if slot["power_w"] > 0
                    else "none"
                )
                if forecast[0][0] <= now:
                    self._quarter_commitment = self.experimental_quarter_plan["slots"][0].copy()
            if id(slot) in manual_ids:
                # §10.30: a manual block is fixed — re-assert its values after the
                # loop above so the export flag and discharge mode stay as set.
                try:
                    override = manual_overrides[
                        datetime.fromisoformat(slot["forecast_start"]).timestamp()
                    ]
                except (KeyError, TypeError, ValueError, AttributeError):
                    override = None
                if override is not None:
                    slot.update(override)
                    slot["power_w"] = round(float(override["power_w"]), 1)
            slot["action"] = slot_action(
                float(slot["power_w"]),
                str(slot.get("charge_source") or "none"),
                str(slot.get("discharge_mode") or "none"),
            )
        # Remember the SOC at the start of the running quarter to measure the planned
        # slot's predicted end SOC against reality when the quarter rolls over.
        if forecast[0][0] <= now:
            start_ts = forecast[0][0].timestamp()
            track = getattr(self, "_slot_soc_track", None)
            if not isinstance(track, dict) or track.get("start") != start_ts:
                self._slot_soc_track = {"start": start_ts, "soc_start": float(soc)}
        data["experimental_quarter_plan"] = "experimental"
        data["planned_profit"] = self.experimental_quarter_plan.get("estimated_profit_eur")
        data["planned_power_now"] = planned_power_now(
            getattr(self, "experimental_quarter_plan", {}), now
        )

    def _planner_solar_source(self) -> str:
        """Which solar forecast feeds the planner: 'ml', 'internal' or 'none'."""
        ml_configured = all(
            self.configured_entity_id(key)
            for key in (CONF_SOLAR_HOURLY_TODAY, CONF_SOLAR_HOURLY_TOMORROW)
        )
        internal_ready = bool(
            self._solar_forecast_enabled and (self.solar_details.get("slots") or [])
        )
        if bool(self.settings.get(SET_SOLAR_ML_PLANNER, True)) and ml_configured:
            return "ml"
        if internal_ready:
            return "internal"
        return "none"

    def _experimental_solar_quarters(
        self, now: datetime, source: str = "ml"
    ) -> dict[datetime, float]:
        """Solar quarter kWh for the planner ('ml' or 'internal'), or ML for the now-sensor."""
        if source not in ("ml", "internal"):
            return {}
        timezone = dt_util.get_time_zone(self.hass.config.time_zone)
        if timezone is None:
            return {}
        today = now.astimezone(timezone).date()
        quarters: dict[datetime, float] = {}
        if source == "internal":
            slots = self.solar_details.get("slots") or []
            for slot in slots:
                try:
                    start = datetime.fromisoformat(slot["start"])
                    pv_w = slot.get("pv_w")
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue
                if pv_w is None or start.tzinfo is None:
                    continue
                quarters[start.astimezone(UTC)] = float(pv_w) * 0.25 / 1000
            if slots:
                # The in-progress quarter is not in the slot list; estimate it
                # with the first upcoming slot so the current plan slot is covered.
                try:
                    first_pv = slots[0].get("pv_w")
                    if first_pv is not None:
                        current = now.astimezone(UTC).replace(
                            minute=now.astimezone(UTC).minute // 15 * 15,
                            second=0,
                            microsecond=0,
                        )
                        quarters.setdefault(current, float(first_pv) * 0.25 / 1000)
                except (TypeError, ValueError, AttributeError):
                    pass
            return quarters
        for key, day_offset, attribute in (
            (CONF_SOLAR_HOURLY_TODAY, 0, "hourly_forecast"),
            (CONF_SOLAR_HOURLY_TOMORROW, 1, "hours"),
        ):
            entity_id = self.configured_entity_id(key)
            state = self.hass.states.get(entity_id) if entity_id else None
            if (
                state is None
                or state.state in ("unknown", "unavailable")
                or str(state.attributes.get("unit_of_measurement", "")).casefold() != "kwh"
            ):
                continue
            quarters.update(
                hourly_forecast_quarters(
                    state.attributes.get(attribute),
                    day=today + timedelta(days=day_offset),
                    timezone=timezone,
                )
            )
        return quarters

    def _read_prices(self, data: dict[str, float | str | None], now: datetime) -> None:
        """Parse the forecast and derive the current tax-free price."""
        # Without a dedicated forecast sensor, the price sensor's own attribute is used.
        forecast_entity_id = self.configured_entity_id(
            CONF_PRICE_FORECAST
        ) or self.configured_entity_id(CONF_ELECTRICITY_PRICE)
        forecast_state = self.hass.states.get(forecast_entity_id) if forecast_entity_id else None
        forecast = forecast_state.attributes.get("forecast") if forecast_state is not None else None
        self.price_forecast = parse_price_forecast(forecast)
        taxes = parse_forecast_tax(forecast)
        self.price_forecast_taxes = taxes
        started = [start for start in taxes if start <= now]
        tax = taxes[max(started)] if started else float(self.settings[SET_TAX])
        data["tax_used"] = tax
        price = data.get(CONF_ELECTRICITY_PRICE)
        data["price_tax_free"] = price - tax if isinstance(price, float) else None  # type: ignore[operator]

        upcoming = [price for start, price in self.price_forecast if start > now]
        data["price_forecast_points"] = float(len(upcoming))
        data["forecast_lowest_price"] = min(upcoming) if upcoming else None
        data["forecast_highest_price"] = max(upcoming) if upcoming else None

    def _track(
        self,
        data: dict[str, float | str | None],
        now: datetime,
        phases: tuple,
        battery_power: float | None,
    ) -> None:
        """Advance cycle/earnings tracking and the stored-energy write-down."""
        price = data.get(CONF_ELECTRICITY_PRICE)
        tax = data.get("tax_used")
        grid = sum(phases) if None not in phases else None
        export_price = None
        if isinstance(price, float) and isinstance(tax, float):
            export_price = price if self.settings[SET_EXPORT_INCLUDES_TAX] else price - tax
        self.tracker.update(
            now=now,
            day=dt_util.as_local(now).date().isoformat(),
            soc_pct=data.get(CONF_BATTERY_SOC),  # type: ignore[arg-type]
            battery_power_w=battery_power,
            grid_import_w=grid,
            import_price=price if isinstance(price, float) else None,
            export_price=export_price,
        )
        state = self.tracker.state
        upcoming = [forecast for start, forecast in self.price_forecast if start > now]
        soc = data.get(CONF_BATTERY_SOC)
        wait_h = float(self.settings[SET_WRITEDOWN_WAIT])
        min_soc = float(self.settings[SET_WRITEDOWN_SOC])
        if self.tracker.write_down(
            now=now,
            soc_pct=soc if isinstance(soc, float) else None,
            forecast_prices=upcoming,
            wait_h=wait_h,
            min_soc_pct=min_soc,
            fraction_per_day=float(self.settings[SET_WRITEDOWN_RATE]) / 100,
        ):
            persistent_notification.async_create(
                self.hass,
                f"The battery has not discharged for over {wait_h:.0f} hours while "
                f"above {min_soc:.0f}% charge, so the value of the stored energy "
                f"is being lowered towards the market price (now {state.stored_value:.3f} "
                "EUR/kWh).",
                title="Nexus Controller",
                notification_id=f"{DOMAIN}_stored_value_writedown",
            )
        data["cycles_today"] = state.cycles_today
        data["cycles_total"] = state.cycles_total
        data["earned_today"] = state.earned_today
        # §10.29: expose the correction as a MULTIPLIER (effective / configured) so the
        # user can multiply the configured battery size to get the planner's capacity.
        data["capacity_multiplier"] = (
            round(self.effective_capacity_kwh / self.battery_capacity_kwh, 6)
            if self.battery_capacity_kwh > 0
            else None
        )
        data["effective_capacity_kwh"] = round(self.effective_capacity_kwh, 4)

    def _read_solar(self, data: dict[str, float | str | None], now: datetime) -> float:
        """Return expected free PV charge in kWh, and publish the surplus estimate."""
        data["solar_surplus_forecast"] = None
        entity_id = self.configured_entity_id(CONF_SOLAR_FORECAST)
        state = self.hass.states.get(entity_id) if entity_id else None
        sun = self.hass.states.get("sun.sun")
        if state is None or sun is None:
            return 0.0
        forecast_kwh = parse_energy_kwh(state.state, state.attributes.get("unit_of_measurement"))
        hours = daylight_hours(
            above_horizon=sun.state == "above_horizon",
            next_rising=dt_util.parse_datetime(str(sun.attributes.get("next_rising"))),
            next_setting=dt_util.parse_datetime(str(sun.attributes.get("next_setting"))),
            now=now,
        )
        # Expected house energy over the same daylight window, from the demand forecast.
        house_kwh = None
        if hours:
            next_rising = dt_util.parse_datetime(str(sun.attributes.get("next_rising")))
            next_setting = dt_util.parse_datetime(str(sun.attributes.get("next_setting")))
            window_start = window_end = None
            if next_setting is not None:
                if sun.state == "above_horizon":
                    window_start, window_end = now, next_setting
                elif next_rising is not None and next_setting > next_rising:
                    window_start, window_end = next_rising, next_setting
            if window_start is not None and window_end > window_start:
                slots = (getattr(self, "demand_details", None) or {}).get("slots") or []
                if slots:
                    house_kwh = house_energy_kwh(slots, window_start, window_end)
        avg_load_w = house_kwh * 1000 / hours if house_kwh is not None and hours else None
        surplus = solar_surplus_kwh(forecast_kwh, avg_load_w, hours)
        data["solar_surplus_forecast"] = surplus
        return surplus or 0.0

    def _plan(
        self,
        data: dict[str, float | str | None],
        now: datetime,
        battery_power: float | None,
        solar_fill: float,
    ) -> DispatchPlan:
        """Return the strategy's proposed action and publish it as the shadow proposal."""
        if battery_power is None:
            data["shadow_mode"] = "idle"
            data["shadow_power"] = None
            data["shadow_reason"] = "battery_power_not_configured"
            return DispatchPlan("idle", 0.0, "battery_power_not_configured")

        upcoming_points = [(start, price) for start, price in self.price_forecast if start > now]
        slot_hours = infer_slot_hours([start for start, _ in upcoming_points])
        remaining = 1.0
        if upcoming_points:
            remaining = (upcoming_points[0][0] - now).total_seconds() / (slot_hours * 3600)
        horizon_end = now + timedelta(hours=24)
        phases = tuple(data.get(key) for key in PHASE_POWER_ENTITIES)
        load = sum(phases) + battery_power if None not in phases else None  # type: ignore[arg-type]
        plan = propose_shadow_action(
            phase_imports_w=phases,  # type: ignore[arg-type]
            battery_power_w=battery_power,
            soc_pct=data.get(CONF_BATTERY_SOC),  # type: ignore[arg-type]
            price=data.get(CONF_ELECTRICITY_PRICE),  # type: ignore[arg-type]
            pv_power_w=data.get(PV_POWER_ENTITIES[0]),  # type: ignore[arg-type]
            upcoming_prices=[price for start, price in upcoming_points if start <= horizon_end],
            slot_hours=slot_hours,
            fuse_limit_amps=self._number(CONF_FUSE_LIMIT, DEFAULT_FUSE_LIMIT_A),
            phase_headroom_w=float(self.settings[SET_RESERVED_ROOM]),
            settings=self._shadow_settings(float(data.get("tax_used") or 0.0)),  # type: ignore[arg-type]
            solar_fill_kwh=solar_fill,
            first_slot_remaining=remaining,
            expected_discharge_w=max(load or 0.0, 500.0),
            stored_value_eur_kwh=self.tracker.state.stored_value,
        )
        data["shadow_mode"] = plan.mode
        data["shadow_power"] = plan.power_w
        data["shadow_reason"] = plan.reason
        return plan

    def _discharge_threshold(self) -> float:
        """Price from which stored energy is worth spending: its cost plus desired earnings."""
        threshold = self.tracker.state.stored_value + float(self.settings[SET_MIN_EARNINGS])
        floor = float(self.settings[SET_DISCHARGE_PRICE_ABOVE])
        # Dispatch requires the discharge threshold to stay above the charge threshold.
        return max(threshold, floor, float(self.settings[SET_MAX_CHARGE_PRICE]) + 0.01)

    def _shadow_settings(self, tax: float) -> ShadowSettings:
        """Build strategy settings; min earnings already includes any battery wear."""
        earnings = float(self.settings[SET_MIN_EARNINGS])
        export_tax = 0.0 if self.settings[SET_EXPORT_INCLUDES_TAX] else tax
        return ShadowSettings(
            dispatch=DispatchSettings(
                charge_price_below=float(self.settings[SET_MAX_CHARGE_PRICE]),
                discharge_price_above=self._discharge_threshold(),
                min_soc_pct=float(self.settings[SET_MIN_DISCHARGE_SOC]),
                max_soc_pct=100.0,
                solar_inhibit_discharge_above_w=float(self.settings[SET_SOLAR_BLOCK]),
            ),
            net_charge=NetChargeSettings(earnings, ROUND_TRIP_EFFICIENCY, MAX_BATTERY_POWER_W),
            export=ExportSettings(
                earnings,
                ROUND_TRIP_EFFICIENCY,
                export_tax,
                0.0,
                _export_reserve_soc(
                    float(self.settings[SET_MIN_DISCHARGE_SOC]),
                    bool(self.settings[SET_EXPORT_INCLUDES_TAX]),
                ),
                MAX_BATTERY_POWER_W,
            ),
            capacity_kwh=self.effective_capacity_kwh,
        )

    def _tuning(self) -> PIDTuning:
        """PID settings; the proportional step shrinks for meters faster than the reference."""
        scale = min(1.0, self.sample_estimator.interval_s / GAIN_REFERENCE_INTERVAL_S)
        kp = float(self.settings[SET_PID_KP]) * scale
        ki = float(self.settings[SET_PID_KI])
        kd = float(self.settings[SET_PID_KD])
        return PIDTuning(
            kp_charge=kp,
            ki_charge=ki,
            kd_charge=kd,
            kp_discharge=kp,
            ki_discharge=ki,
            kd_discharge=kd,
            integral_limit_ws=PID_INTEGRAL_LIMIT_WS,
            filter_alpha=PID_FILTER_ALPHA,
            start_error_w=float(self.settings[SET_PID_START_ERROR]),
            stop_error_w=float(self.settings[SET_PID_STOP_ERROR]),
        )

    async def _async_control(
        self,
        data: dict[str, float | str | None],
        plan: DispatchPlan,
        phases: tuple,
        battery_power: float | None,
        limits: tuple[float | None, float | None],
    ) -> None:
        """Turn the plan into a command when control is enabled and a fresh grid sample exists."""
        data["control_mode"] = "idle"
        data["control_power"] = 0.0
        if self._manual_mode and time.monotonic() >= self._manual_until:
            await self._async_end_manual("manual_timeout")
        if not self.settings[SET_CONTROL_ENABLED] and self._manual_mode is None:
            data["control_status"] = self._control_status if self._control_was_on else "disabled"
            return
        planner_active = self._manual_mode is None and self.settings.get(
            SET_PLANNER_OVERRIDE, False
        )
        watchdog_plan = None
        if self._controlled_samples == self._grid_samples:
            if planner_active and self._control_was_on:
                watchdog_plan = self._planner_action(
                    data, dt_util.utcnow(), phases, battery_power, limits
                )
            if watchdog_plan is None or watchdog_plan.mode != "idle":
                previous_data = getattr(self, "data", None)
                if self._control_was_on and isinstance(previous_data, dict):
                    data["control_mode"] = previous_data.get("control_mode", "idle")
                    data["control_power"] = previous_data.get("control_power", 0.0)
                data["control_status"] = self._control_status
                return
        self._controlled_samples = self._grid_samples
        self._control_was_on = True

        if planner_active:
            plan = watchdog_plan or self._planner_action(
                data, dt_util.utcnow(), phases, battery_power, limits
            )
        command = plan
        status = "ok"
        if self._manual_mode:
            command, status = await self._manual_command(data, limits)
        elif battery_power is None or None in phases or limits[0] is None or limits[1] is None:
            command, status = DispatchPlan("idle", 0.0, "inputs_unavailable"), "inputs_unavailable"
        elif plan.reason in PID_REASONS:
            # Load without the battery: below the minimum there is nothing worth regulating.
            base_net = sum(phases) + battery_power
            offset = float(self.settings[SET_DISCHARGE_OFFSET])
            # The setpoint shift below would otherwise exceed the load that is being regulated.
            minimum = max(float(self.settings[SET_MIN_CONTROL_POWER]), offset)
            if (plan.mode == "discharge" and base_net < minimum) or (
                plan.mode == "charge" and base_net > -minimum
            ):
                self._pid_memory = PIDMemory()
                command = DispatchPlan("idle", 0.0, "below_min_control_power")
                status = command.reason
            else:
                # A closed loop cancels any added output, so the offset shifts the setpoint:
                # discharge settles at this much export, charge at this much import.
                shift = offset if plan.mode == "discharge" else -offset
                pid_limits = limits
                if planner_active:
                    pid_limits = (
                        min(limits[0], plan.power_w) if plan.mode == "charge" else limits[0],
                        min(limits[1], plan.power_w) if plan.mode == "discharge" else limits[1],
                    )
                command = self._pid_command(plan, sum(phases) + shift, battery_power, pid_limits)
                if planner_active and command.mode == plan.mode:
                    command = DispatchPlan(
                        command.mode, min(command.power_w, plan.power_w), command.reason
                    )
                status = command.reason
        else:
            self._pid_memory = PIDMemory()
            if plan.mode == "idle":
                status = plan.reason

        if status == "planned_inputs_unavailable":
            log_failure = getattr(self, "_log_planner_input_failure", None)
            if log_failure is not None:
                log_failure(dt_util.utcnow(), data, phases, battery_power, limits)
        else:
            if hasattr(self, "_last_planner_input_warning_signature"):
                self._last_planner_input_warning_signature = None

        try:
            actuator = self._get_actuator()
            applied = await actuator.async_apply(
                command.mode,
                command.power_w,
                min_interval_s=self.sample_estimator.interval_s,
                direction_delay_s=float(self.settings[SET_DIRECTION_DELAY]),
            )
        except ActuatorError as err:
            _LOGGER.error("Battery control stopped: %s", err)
            self.settings[SET_CONTROL_ENABLED] = False
            self.settings[SET_PLANNER_OVERRIDE] = False
            self._quarter_refresh_pending = False
            self._manual_mode = None
            await self._async_release()
            self._control_status = f"error: {err}"
            data["control_status"] = self._control_status
            return
        self._control_status = f"{status}/{applied}"
        data["control_mode"] = command.mode
        data["control_power"] = command.power_w
        data["control_status"] = self._control_status

    def _pid_command(
        self,
        plan: DispatchPlan,
        net_import_w: float,
        battery_power: float,
        limits: tuple[float | None, float | None],
    ) -> DispatchPlan:
        """Run the closed loop on the measured grid power for NOM-style modes."""
        charge, discharge = max(-battery_power, 0.0), max(battery_power, 0.0)
        tuning = self._tuning()
        result = simulate_closed_loop_step(
            net_import_w=net_import_w,
            actual_charge_power_w=charge,
            actual_discharge_power_w=discharge,
            permitted_mode=plan.mode,
            max_charge_power_w=limits[0],
            max_discharge_power_w=limits[1],
            interval_seconds=self.sample_estimator.interval_s,
            tuning=tuning,
            memory=self._pid_memory,
        )
        self._pid_memory = result.memory
        command = result.plan
        if command.mode != "idle":
            return command

        # Inside the deadband, or just overshot: ease off or hold instead of dropping to zero.
        active = discharge if plan.mode == "discharge" else charge
        if active < HOLD_POWER_W:
            return command
        if command.reason == "hysteresis_deadband":
            return DispatchPlan(plan.mode, active, "deadband_hold")
        if command.reason == "power_direction_conflicts_with_permission":
            direction = 1 if plan.mode == "discharge" else -1
            eased = max(active + tuning.kp_discharge * net_import_w * direction, 0.0)
            return DispatchPlan(plan.mode if eased > 0 else "idle", eased, "overshoot_ease")
        return command

    def _get_actuator(self) -> BatteryActuator:
        if self._actuator is None:
            ids = [
                self.configured_entity_id(key)
                for key in (
                    CONF_CHARGE_ENABLE,
                    CONF_CHARGE_POWER,
                    CONF_DISCHARGE_ENABLE,
                    CONF_DISCHARGE_POWER,
                )
            ]
            if not all(ids):
                raise ActuatorError("charge/discharge control entities are not configured")
            self._actuator = BatteryActuator(self.hass, *ids)  # type: ignore[arg-type]
        return self._actuator

    async def _async_release(self) -> None:
        """Turn forced charge/discharge off, logging instead of raising."""
        self._control_was_on = False
        self._pid_memory = PIDMemory()
        try:
            await self._get_actuator().async_release()
        except ActuatorError as err:
            _LOGGER.error("Releasing the battery failed: %s", err)

    def _battery_power(self) -> float | None:
        """Measured net battery power in W (positive discharges), if a sensor is configured."""
        entity_id = self.configured_entity_id(CONF_BATTERY_POWER)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None:
            return None
        return sum_power_states([(state.state, state.attributes.get("unit_of_measurement"))])

    def _powersave_data(self) -> dict[str, float]:
        return {
            "maintenance_timestamp": dt_util.utcnow().timestamp()
            + self._powersave_memory.maintenance_s
            - time.monotonic()
        }

    async def _async_set_inverter_power(self, on: bool) -> bool:
        entity_id = self.configured_entity_id(CONF_INVERTER_POWER)
        if not entity_id or not entity_id.startswith("switch."):
            return False
        state = self.hass.states.get(entity_id)
        if state is None:
            return False
        if state.state == ("on" if on else "off"):
            return True
        try:
            await self.hass.services.async_call(
                "switch", "turn_on" if on else "turn_off", {"entity_id": entity_id}, blocking=True
            )
        except Exception as err:
            _LOGGER.error("Setting inverter power failed: %s", err)
            return False
        return True

    async def _async_powersave_step(
        self,
        data: dict[str, float | str | None],
        now: datetime,
        phases: tuple,
        battery_power: float | None,
        limits: tuple[float | None, float | None],
    ) -> bool:
        """Apply an opted-in powersave decision and gate commands on confirmed warmup."""
        entity_id = self.configured_entity_id(CONF_INVERTER_POWER)
        if not entity_id:
            data["powersave_status"] = "not_configured"
            self.powersave_details = {"configured": False}
            return True
        state = self.hass.states.get(entity_id)
        inverter_on = (
            state.state == "on" if state is not None and state.state in ("on", "off") else None
        )
        enabled = bool(self.settings[SET_POWERSAVE_ENABLED])
        planner_enabled = bool(
            self.settings[SET_PLANNER_OVERRIDE] and self.settings[SET_CONTROL_ENABLED]
        )

        known = getattr(self, "_powersave_inverter_known", False)
        if inverter_on is not None:
            if not known:
                _LOGGER.info(
                    "Inverter power state after start: %s", "on" if inverter_on else "off"
                )
            known = True
            self._powersave_inverter_known = True
        if enabled and inverter_on is None and not known:
            # Startup gate: do not touch the inverter and block control/planning until
            # its power state has been read at least once.
            data["powersave_status"] = "waiting_for_inverter_state"
            self.powersave_details = {
                "configured": True,
                "enabled": enabled,
                "inverter_power": "unknown",
                "requested_power": None,
            }
            return False
        now_s = time.monotonic()
        window = None
        ages = self._planner_measurement_ages(now)
        interval = self.sample_estimator.interval_s
        max_measurement_age = (
            max(MIN_MEASUREMENT_MAX_AGE_S, interval * 3)
            if math.isfinite(interval) and interval > 0
            else None
        )
        readings_fresh = measurement_ages_fresh(ages, max_measurement_age)
        plan_earnings = self.experimental_quarter_plan.get("minimum_earnings_eur_kwh")
        if (
            enabled
            and planner_enabled
            and readings_fresh
            and isinstance(plan_earnings, (int, float))
            and math.isfinite(plan_earnings)
            and plan_earnings == self.settings[SET_MIN_EARNINGS]
        ):
            action = self._planner_action(data, now, phases, battery_power, limits)
            if action.reason not in (
                "planner_unavailable_or_stale",
                "planner_price_mismatch",
                "planned_inputs_unavailable",
            ):
                window = schedule_window(self.experimental_quarter_plan.get("slots"), now)
        plan_end = now_s + window[0] - now.timestamp() if window is not None else None
        next_work = (
            now_s + window[1] - now.timestamp()
            if window is not None and window[1] is not None
            else None
        )
        try:
            settings = PowerSaveSettings(
                cooldown_s=float(self.settings[SET_POWERSAVE_COOLDOWN]) * 60,
                lead_s=max(float(self.settings[SET_POWERSAVE_LEAD]) * 60, 60.0) + 10,
                maintenance_interval_s=float(self.settings[SET_POWERSAVE_INTERVAL]) * 3600 - 10,
                maintenance_duration_s=float(self.settings[SET_POWERSAVE_DURATION]) * 60,
                min_soc_pct=float(self.settings[SET_POWERSAVE_MIN_SOC]),
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            data["powersave_status"] = "invalid_settings_or_clock"
            self.powersave_details = {"configured": True, "enabled": enabled}
            if enabled or self._powersave_wake_pending:
                await self._async_set_inverter_power(True)
            return False
        decision = decide_powersave(
            now_s=now_s,
            inverter_on=inverter_on,
            enabled=enabled,
            planner_enabled=planner_enabled,
            plan_valid=window is not None,
            schedule_end_s=plan_end,
            next_work_s=next_work,
            soc_pct=data.get(CONF_BATTERY_SOC),  # type: ignore[arg-type]
            battery_power_w=battery_power,
            readings_fresh=readings_fresh,
            manual_active=self._manual_mode is not None,
            memory=self._powersave_memory,
            settings=settings,
            owns_off=getattr(self, "_powersave_owns_off", False),
        )
        self._powersave_memory = decision.memory
        data["powersave_status"] = decision.reason
        measurements = self._planner_measurement_diagnostics(now, max_measurement_age)
        phase_group_fresh = any(
            measurements.get(key, {}).get("fresh", False) for key in PHASE_POWER_ENTITIES
        )
        self.powersave_details = {
            "configured": True,
            "enabled": enabled,
            "inverter_power": (
                "on" if inverter_on is True else "off" if inverter_on is False else "unknown"
            ),
            "requested_power": decision.power if enabled or self._powersave_wake_pending else None,
            "measurements_fresh": readings_fresh,
            "measurement_max_age_s": max_measurement_age,
            "phase_group_fresh": phase_group_fresh,
            "measurements": measurements,
            "measurement_lockout": getattr(self, "_powersave_measurement_lockout", False),
        }
        if decision.reason != "invalid_settings_or_clock":
            def at(value: float | None) -> str | None:
                if value is None or not math.isfinite(value):
                    return None
                try:
                    return (now + timedelta(seconds=value - now_s)).isoformat()
                except OverflowError:
                    return None

            self.powersave_details.update(
                inverter_on_since=at(decision.memory.on_since_s),
                last_unavailable_at=at(decision.memory.last_unavailable_s),
                cooldown_until=at(
                    max(
                        decision.memory.started_s,
                        decision.memory.last_activity_s,
                        decision.memory.on_since_s
                        if decision.memory.on_since_s is not None
                        else decision.memory.started_s,
                        decision.memory.last_unavailable_s
                        if decision.memory.last_unavailable_s is not None
                        else decision.memory.started_s,
                    )
                    + settings.cooldown_s
                ),
                control_ready_at=at(
                    decision.memory.on_since_s + settings.warmup_s
                    if decision.memory.on_since_s is not None
                    else None
                ),
                next_planned_work_at=at(next_work),
                planned_wake_at=at(next_work - settings.lead_s if next_work is not None else None),
                maintenance_start_at=at(
                    decision.memory.maintenance_s
                    + settings.maintenance_interval_s
                    - settings.maintenance_duration_s
                ),
            )
        if decision.memory.maintenance_s - self._powersave_saved_maintenance >= 60:
            self._powersave_saved_maintenance = decision.memory.maintenance_s
            self._powersave_store.async_delay_save(self._powersave_data, 60)
        if (
            enabled
            and inverter_on is False
            and decision.reason == "measurements_unavailable"
            and getattr(self, "_powersave_owns_off", False)
        ):
            measurements = self.powersave_details.get("measurements", {})
            phase_group_fresh = bool(self.powersave_details.get("phase_group_fresh", False))
            failed_measurements = {
                key: details
                for key, details in measurements.items()
                if not details.get("fresh", False)
                and not (phase_group_fresh and key in PHASE_POWER_ENTITIES)
            }
            _LOGGER.error(
                "Powersave measurement lockout: inverter was off under Nexus control; "
                "max_age_s=%s phase_group_fresh=%s failed_measurements=%s "
                "soc_pct=%r battery_power_w=%r",
                max_measurement_age,
                phase_group_fresh,
                failed_measurements or "none reported; inspect measurement values",
                data.get(CONF_BATTERY_SOC),
                battery_power,
            )
            self.settings[SET_POWERSAVE_ENABLED] = False
            self._powersave_wake_pending = True
            self._powersave_owns_off = False
            self._powersave_measurement_lockout = True
            data["powersave_status"] = "measurements_lockout"
            self.powersave_details.update(
                enabled=False, measurement_lockout=True, requested_power="on"
            )
        elif getattr(self, "_powersave_measurement_lockout", False) and not enabled:
            data["powersave_status"] = "measurements_lockout"
        if self._powersave_wake_pending and inverter_on:
            self._powersave_wake_pending = False
        if (enabled or self._powersave_wake_pending) and decision.power == "on":
            if inverter_on is not True:
                if not await self._async_set_inverter_power(True):
                    data["powersave_status"] = "inverter_write_failed"
            else:
                self._powersave_owns_off = False
        elif enabled and decision.power == "off" and inverter_on is True:
            force_states = [
                self.hass.states.get(self.configured_entity_id(key))
                for key in (CONF_CHARGE_ENABLE, CONF_DISCHARGE_ENABLE)
            ]
            if all(force is not None and force.state == "off" for force in force_states):
                self._powersave_memory = replace(self._powersave_memory, on_since_s=None)
                if await self._async_set_inverter_power(False):
                    self._powersave_owns_off = True
                else:
                    data["powersave_status"] = "inverter_write_failed"
                return False
            data["powersave_status"] = "waiting_for_forced_modes_to_stop"
            return bool(
                decision.memory.on_since_s is not None
                and now_s - decision.memory.on_since_s >= settings.warmup_s
            )
        return bool(inverter_on and decision.ready_for_control)

    def _planner_measurement_diagnostics(
        self, now: datetime, max_age_s: float | None
    ) -> dict[str, dict[str, object]]:
        """Describe individual report ages and whether any phase refreshed as a group."""
        details = {}
        for key in (*PHASE_POWER_ENTITIES, CONF_BATTERY_SOC, CONF_BATTERY_POWER):
            entity_id = self.configured_entity_id(key)
            state = self.hass.states.get(entity_id) if entity_id else None
            reported = (
                getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
                if state is not None
                else None
            )
            age = (
                now.timestamp() - reported.timestamp()
                if isinstance(reported, datetime) and reported.tzinfo is not None
                else None
            )
            details[key] = {
                "entity_id": entity_id,
                "state": state.state if state is not None else None,
                "age_s": round(age, 2) if age is not None else None,
                "fresh": (
                    state is not None
                    and state.state not in ("unknown", "unavailable")
                    and age is not None
                    and max_age_s is not None
                    and 0 <= age <= max_age_s
                ),
            }
        phase_group_fresh = any(details[key]["fresh"] for key in PHASE_POWER_ENTITIES)
        for key in PHASE_POWER_ENTITIES:
            details[key]["phase_group_fresh"] = phase_group_fresh
        return details

    def _log_planner_input_failure(
        self,
        now: datetime,
        data: dict[str, float | str | None],
        phases: tuple,
        battery_power: float | None,
        limits: tuple[float | None, float | None],
    ) -> None:
        """Log the measurement snapshot once per distinct planner-input failure."""
        interval = self.sample_estimator.interval_s
        max_age_s = (
            max(MIN_MEASUREMENT_MAX_AGE_S, interval * 3)
            if math.isfinite(interval) and interval > 0
            else None
        )
        measurements = self._planner_measurement_diagnostics(now, max_age_s)
        phase_group_fresh = any(
            measurements.get(key, {}).get("fresh", False) for key in PHASE_POWER_ENTITIES
        )
        failed = {
            key: details
            for key, details in measurements.items()
            if not details["fresh"]
            and not (phase_group_fresh and key in PHASE_POWER_ENTITIES)
        }
        signature = tuple(
            (key, str(details["state"])) for key, details in failed.items()
        ) or (("planner_values", "unavailable_or_invalid"),)
        if signature == self._last_planner_input_warning_signature:
            return
        self._last_planner_input_warning_signature = signature
        _LOGGER.warning(
            "Quarter-plan inputs unavailable; max_age_s=%s phase_group_fresh=%s "
            "failed_measurements=%s dispatch_values=%s",
            max_age_s,
            phase_group_fresh,
            failed or "none; one or more planner values or slot fields are invalid",
            {
                "phases_w": phases,
                "soc_pct": data.get(CONF_BATTERY_SOC),
                "battery_power_w": battery_power,
                "pv_power_w": data.get(PV_POWER_ENTITIES[0]),
                "limits_w": limits,
            },
        )

    def _planner_measurement_ages(self, now: datetime) -> tuple[float, ...] | None:
        """Return ages of the configured phase, SOC and battery power reports."""
        ages = []
        for key in (*PHASE_POWER_ENTITIES, CONF_BATTERY_SOC, CONF_BATTERY_POWER):
            entity_id = self.configured_entity_id(key)
            state = self.hass.states.get(entity_id) if entity_id else None
            if state is None or state.state in ("unknown", "unavailable"):
                return None
            reported = getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
            if not isinstance(reported, datetime) or reported.tzinfo is None:
                return None
            ages.append(now.timestamp() - reported.timestamp())
        return tuple(ages)

    def _planner_action(
        self,
        data: dict[str, float | str | None],
        now: datetime,
        phases: tuple,
        battery_power: float | None,
        limits: tuple[float | None, float | None],
    ) -> DispatchPlan:
        """Validate the current experimental plan against live inputs without writing."""
        idle = DispatchPlan("idle", 0.0, "planner_unavailable_or_stale")
        if self._quarter_status != "experimental" or now.tzinfo is None:
            return idle
        try:
            created = datetime.fromisoformat(self.experimental_quarter_plan["generated_at"])
            age = now.timestamp() - created.timestamp()
            max_age = plan_interval_s(getattr(self, "settings", {}) or {}) + 60.0
            if created.tzinfo is None or not 0 <= age <= max_age:
                return idle
            planned_earnings = float(self.experimental_quarter_plan["minimum_earnings_eur_kwh"])
            current_earnings = float(self.settings[SET_MIN_EARNINGS])
            if not math.isfinite(planned_earnings) or not math.isfinite(current_earnings):
                return idle
            slots = self.experimental_quarter_plan["slots"]
            current = None
            observed_forecast = {start.timestamp(): price for start, price in self.price_forecast}
            for slot in slots:
                tariff_start = datetime.fromisoformat(slot["forecast_start"])
                if tariff_start.tzinfo is None:
                    return idle
                if tariff_start.timestamp() + 900 > now.timestamp():
                    planned_quote = float(slot["price_eur_kwh"])
                    observed_quote = observed_forecast.get(tariff_start.timestamp())
                    planned_tax = float(slot["export_tax_eur_kwh"])
                    current_tax = (
                        0.0
                        if self.settings[SET_EXPORT_INCLUDES_TAX]
                        else self.price_forecast_taxes.get(
                            tariff_start, float(self.settings[SET_TAX])
                        )
                    )
                    if (
                        not math.isfinite(planned_quote)
                        or not math.isfinite(planned_tax)
                        or not math.isfinite(current_tax)
                        or abs(current_tax - planned_tax) > 1e-6
                        or observed_quote is None
                        or not math.isfinite(observed_quote)
                        or abs(observed_quote - planned_quote) > 1e-6
                    ):
                        return idle
                start = datetime.fromisoformat(slot["start"])
                end = start.timestamp() + float(slot["duration_hours"]) * 3600
                if start.tzinfo is not None and start.timestamp() <= now.timestamp() < end:
                    current = slot
            if current is None:
                return idle
            if planned_earnings != current_earnings:
                commitment = getattr(self, "_quarter_commitment", None)
                if not isinstance(commitment, dict) or any(
                    current.get(key) != commitment.get(key)
                    for key in ("forecast_start", "power_w", "charge_source", "discharge_mode")
                ):
                    return idle
            forecast_start = datetime.fromisoformat(current["forecast_start"])
            quote = float(current["price_eur_kwh"])
            current_price = float(data[CONF_ELECTRICITY_PRICE])
            matching_price = next(
                (
                    price
                    for start, price in self.price_forecast
                    if start.timestamp() == forecast_start.timestamp()
                ),
                None,
            )
            if (
                forecast_start.tzinfo is None
                or not forecast_start.timestamp()
                <= now.timestamp()
                < forecast_start.timestamp() + 900
                or not math.isfinite(quote)
                or not math.isfinite(current_price)
                or matching_price is None
                or abs(matching_price - quote) > 1e-6
            ):
                return idle
            if abs(current_price - quote) > 1e-6:
                return DispatchPlan("idle", 0.0, "planner_price_mismatch")
            interval = float(self.sample_estimator.interval_s)
            if not math.isfinite(interval) or interval <= 0:
                return idle
            minimum_soc = float(self.settings[SET_MIN_DISCHARGE_SOC])
            return current_plan_dispatch(
                current,
                now=now,
                soc_pct=data.get(CONF_BATTERY_SOC),  # type: ignore[arg-type]
                min_soc_pct=minimum_soc,
                export_reserve_soc_pct=_export_reserve_soc(
                    minimum_soc, bool(self.settings[SET_EXPORT_INCLUDES_TAX])
                ),
                max_charge_w=limits[0],
                max_discharge_w=limits[1],
                grid_import_w=sum(phases) if None not in phases else None,
                battery_power_w=battery_power,
                pv_power_w=data.get(PV_POWER_ENTITIES[0]),  # type: ignore[arg-type]
                measurement_ages_s=self._planner_measurement_ages(now),
                max_measurement_age_s=max(MIN_MEASUREMENT_MAX_AGE_S, interval * 3),
            )
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
            return idle

    @property
    def battery_capacity_kwh(self) -> float:
        """Usable battery capacity (kWh) from the config entry, default 20.48."""
        return self._number(CONF_BATTERY_CAPACITY, DEFAULT_BATTERY_CAPACITY_KWH)

    @property
    def effective_capacity_kwh(self) -> float:
        """Capacity used for planning: configured capacity divided by the tracked factor."""
        configured = self.battery_capacity_kwh
        if not self.settings.get(SET_CAPACITY_CORRECTION, True):
            return configured
        factor = getattr(self, "_capacity_factor", 1.0)
        if not isinstance(factor, (int, float)) or not math.isfinite(factor) or factor <= 0:
            factor = 1.0
        factor = min(max(factor, CAPACITY_FACTOR_MIN), CAPACITY_FACTOR_MAX)
        return configured / factor

    def _tracker_data(self) -> dict:
        """Persisted tracker state plus the auto-tracked correction/auto-switch flags."""
        return {
            **self.tracker.as_dict(),
            "capacity_factor": round(self._capacity_factor, 6),
            "capacity_sample_version": CAPACITY_SAMPLE_VERSION,
            "export_tax_auto_off_done": self._export_tax_auto_off_done,
            "manual_plan_anchors": getattr(self, "_manual_plan_anchors", {}),
        }

    def _maybe_auto_disable_export_tax(self, now: datetime) -> None:
        """Turn 'export includes tax' off once at 2027-01-01 local time (2027 rules).

        Runs at most once ever: after the date the flag is persisted, so a later manual
        change of the switch (e.g. for testing the 2026 rules) is never overridden.
        """
        if getattr(self, "_export_tax_auto_off_done", False):
            return
        config = getattr(getattr(self, "hass", None), "config", None)
        tz_name = getattr(config, "time_zone", None)
        timezone = dt_util.get_time_zone(tz_name) if tz_name else UTC
        if now.astimezone(timezone) < EXPORT_TAX_AUTO_OFF_DATE.replace(tzinfo=timezone):
            return
        self._export_tax_auto_off_done = True
        store = getattr(self, "_store", None)
        if store is not None:
            store.async_delay_save(self._tracker_data, 60)
        if not self.settings.get(SET_EXPORT_INCLUDES_TAX, False):
            _LOGGER.info(
                "2027-01-01 reached: 'exported energy paid including tax' is already off; "
                "the one-time auto-switch is marked done"
            )
            return
        _LOGGER.info("2027-01-01 reached: turning 'exported energy paid including tax' off")
        self.set_setting(SET_EXPORT_INCLUDES_TAX, False)
        persistent_notification.async_create(
            self.hass,
            "From 1 January 2027, energy delivered to the grid is no longer paid including "
            "tax. The switch 'Exported energy paid including tax' has been turned off "
            "automatically (once). You can still change it manually at any time.",
            title="Nexus Controller",
            notification_id=f"{DOMAIN}_export_tax_auto_off_2027",
        )

    @staticmethod
    def _capacity_factor_sample(
        discharge_energy_kwh: float,
        soc_delta_pct: float,
        capacity_kwh: float,
        efficiency: float,
    ) -> float | None:
        """§10.29: factor sample from the ACTUAL discharged battery energy vs the actual
        SOC delta of one finished committed quarter (discharge only).

        The old ratio compared actual against *planned* SOC deltas, so DLB-capped
        charge quarters (planned −10 kW, actual −6 kW) corrupted the factor. Now:
        implied usable capacity = (discharge_energy / efficiency) / (−Δsoc/100), and
        the sample is configured / implied (1.0 = the configured capacity is exact).
        Returns None for non-discharge or too-small slots.
        """
        if discharge_energy_kwh < CAPACITY_SAMPLE_MIN_DISCHARGE_KWH:
            return None
        if -soc_delta_pct < CAPACITY_SAMPLE_MIN_SOC_DELTA_PCT:
            return None
        implied_kwh = (discharge_energy_kwh / efficiency) / (-soc_delta_pct / 100)
        if implied_kwh <= 0:
            return None
        sample = capacity_kwh / implied_kwh
        return min(max(sample, CAPACITY_FACTOR_SAMPLE_MIN), CAPACITY_FACTOR_SAMPLE_MAX)

    def _update_capacity_factor(
        self,
        soc: float,
        current_quarter_start: datetime,
        discharge_energy_kwh: float | None = None,
    ) -> None:
        """Fold the finished committed quarter into the EMA capacity correction factor.

        §10.29: only committed DISCHARGE quarters calibrate the factor, and the sample
        uses the ACTUAL battery energy discharged over the quarter
        (``discharge_energy_kwh``) — never the planned power. Charge quarters are
        skipped: DLB caps the actual charge power, so planned-vs-actual mismatches
        there corrupt the ratio. Without an explicit energy (production call site),
        the actual energy is fetched from the recorder asynchronously first.
        """
        if discharge_energy_kwh is None:
            self._schedule_capacity_update(soc, current_quarter_start)
            return
        if not self.settings.get(SET_CAPACITY_CORRECTION, True):
            return
        if not self.settings.get(SET_CONTROL_ENABLED, False):
            return
        if getattr(self, "_manual_mode", None):
            return
        commitment = getattr(self, "_quarter_commitment", None)
        track = getattr(self, "_slot_soc_track", None)
        if not isinstance(commitment, dict) or not isinstance(track, dict):
            return
        try:
            committed_start = datetime.fromisoformat(commitment["forecast_start"]).astimezone(UTC)
        except (KeyError, TypeError, ValueError, AttributeError):
            return
        if committed_start.timestamp() == current_quarter_start.timestamp():
            return  # the committed quarter is still running
        if track.get("start") != committed_start.timestamp():
            return
        planned_power = float(commitment.get("power_w") or 0.0)
        self._slot_soc_track = None
        if planned_power <= 0 or discharge_energy_kwh is None:
            return  # §10.29: discharge-only, actual-energy calibration
        sample = self._capacity_factor_sample(
            discharge_energy_kwh,
            soc - float(track.get("soc_start")),
            self.battery_capacity_kwh,
            ONE_WAY_EFFICIENCY,
        )
        if sample is None:
            return
        previous = getattr(self, "_capacity_factor", 1.0)
        factor = previous + CAPACITY_CORRECTION_ALPHA * (sample - previous)
        self._capacity_factor = min(max(factor, CAPACITY_FACTOR_MIN), CAPACITY_FACTOR_MAX)
        at_bound = self._capacity_factor in (CAPACITY_FACTOR_MIN, CAPACITY_FACTOR_MAX)
        if at_bound and self._capacity_factor != previous:
            _LOGGER.warning(
                "Capacity correction factor hit the ±10%% bound (%.2f); "
                "effective capacity %.3f kWh. If this persists, reconfigure the "
                "actual battery capacity instead.",
                self._capacity_factor,
                self.effective_capacity_kwh,
            )
        self.tracker.capacity_kwh = self.effective_capacity_kwh
        self._store.async_delay_save(self._tracker_data, 60)
        _LOGGER.info(
            "Capacity correction factor updated to %.4f (sample %.4f, discharged "
            "%.3f kWh); effective capacity %.3f kWh",
            self._capacity_factor,
            sample,
            discharge_energy_kwh,
            self.effective_capacity_kwh,
        )

    def _schedule_capacity_update(self, soc: float, current_quarter_start: datetime) -> None:
        """Schedule the async capacity-factor update (recorder energy fetch) safely."""
        create_task = getattr(getattr(self, "hass", None), "async_create_task", None)
        if callable(create_task):
            try:
                create_task(self._async_update_capacity_factor(soc, current_quarter_start))
            except Exception:
                _LOGGER.exception("Could not schedule capacity factor update")

    async def _async_update_capacity_factor(
        self, soc: float, current_quarter_start: datetime
    ) -> None:
        """Fetch the actual battery energy of the finished committed quarter from the
        recorder and fold it into the capacity factor (discharge-only, §10.29)."""
        commitment = getattr(self, "_quarter_commitment", None)
        track = getattr(self, "_slot_soc_track", None)
        if (
            not isinstance(commitment, dict)
            or not isinstance(track, dict)
            or float(commitment.get("power_w") or 0.0) <= 0
        ):
            return
        try:
            committed_start = datetime.fromisoformat(commitment["forecast_start"]).astimezone(UTC)
            duration = float(commitment.get("duration_hours") or 0.25)
        except (KeyError, TypeError, ValueError, AttributeError):
            return
        batt_eid = self.configured_entity_id(CONF_BATTERY_POWER)
        if not batt_eid:
            return
        try:
            from homeassistant.components.recorder.history import get_significant_states

            instance = get_instance(self.hass)
            end = committed_start + timedelta(hours=duration)
            states = await instance.async_add_executor_job(
                partial(
                    get_significant_states,
                    self.hass,
                    committed_start,
                    end,
                    [batt_eid],
                    None,
                    True,
                    True,
                )
            )
        except Exception as err:
            _LOGGER.warning("Capacity factor: battery history fetch failed: %s", err)
            return
        rows = sorted(
            (s.last_updated, parse_numeric_state(s.state))
            for s in states.get(batt_eid, [])
            if parse_numeric_state(s.state) is not None
        )
        if len(rows) < 2:
            return
        energy_kwh = 0.0
        prev_t, prev_w = rows[0]
        if prev_t > committed_start:
            # prepend the state at the quarter start
            first = self.hass.states.get(batt_eid)
            start_w = parse_numeric_state(first.state) if first is not None else None
            if start_w is not None:
                rows.insert(0, (committed_start, start_w))
                prev_t, prev_w = rows[0]
        for ts, w in rows[1:]:
            if ts <= committed_start:
                prev_t, prev_w = ts, w
                continue
            if ts >= end:
                energy_kwh += (prev_w + w) / 2 * (end - prev_t).total_seconds() / 3600 / 1000
                break
            energy_kwh += (prev_w + w) / 2 * (ts - prev_t).total_seconds() / 3600 / 1000
            prev_t, prev_w = ts, w
        self._update_capacity_factor(soc, current_quarter_start, energy_kwh)

    def _number(self, key: str, default: float) -> float:
        """Return a configured numeric option or its safe default."""
        value = self.entry.options.get(key, self.entry.data.get(key, default))
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def configured_entity_id(self, key: str) -> str | None:
        """Return the configured entity ID for a mapping key."""
        return self.entry.options.get(key, self.entry.data.get(key))

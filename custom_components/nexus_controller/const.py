"""Constants for Nexus Controller."""

from datetime import datetime
from typing import Final

DOMAIN: Final = "nexus_controller"
NAME: Final = "Nexus Controller"

CONF_GRID_POWER_L1: Final = "grid_power_l1_entity"
CONF_GRID_POWER_L2: Final = "grid_power_l2_entity"
CONF_GRID_POWER_L3: Final = "grid_power_l3_entity"
CONF_PV_POWER: Final = "pv_power_entity"
CONF_PV_POWER_2: Final = "pv_power_entity_2"
CONF_PV_POWER_3: Final = "pv_power_entity_3"
CONF_BATTERY_SOC: Final = "battery_soc_entity"
CONF_ELECTRICITY_PRICE: Final = "electricity_price_entity"
CONF_PRICE_FORECAST: Final = "price_forecast_entity"
CONF_BATTERY_POWER: Final = "battery_power_entity"
CONF_SOLAR_FORECAST: Final = "solar_forecast_entity"
CONF_SOLAR_HOURLY_TODAY: Final = "solar_hourly_today_entity"
CONF_SOLAR_HOURLY_TOMORROW: Final = "solar_hourly_tomorrow_entity"
CONF_CHARGE_ENABLE: Final = "charge_enable_entity"
CONF_CHARGE_POWER: Final = "charge_power_entity"
CONF_DISCHARGE_ENABLE: Final = "discharge_enable_entity"
CONF_DISCHARGE_POWER: Final = "discharge_power_entity"
CONF_INVERTER_POWER: Final = "inverter_power_entity"
CONF_FUSE_LIMIT: Final = "fuse_limit_amps"
CONF_BATTERY_CAPACITY: Final = "battery_capacity_kwh"
CONF_HOUSE_POWER: Final = "house_power_entity"
CONF_HEATPUMP_POWER: Final = "heatpump_power_entity"
CONF_DEMAND_WEATHER: Final = "demand_weather_entity"
CONF_OUTDOOR_TEMP: Final = "outdoor_temp_entity"
CONF_DEMAND_EXCLUDE_1: Final = "demand_exclude_entity_1"
CONF_DEMAND_EXCLUDE_2: Final = "demand_exclude_entity_2"
CONF_DEMAND_EXCLUDE_3: Final = "demand_exclude_entity_3"
DEMAND_EXCLUDE_KEYS: Final = (
    CONF_DEMAND_EXCLUDE_1,
    CONF_DEMAND_EXCLUDE_2,
    CONF_DEMAND_EXCLUDE_3,
)

# Legacy config keys, only read to seed the new setting entities.
LEGACY_PHASE_HEADROOM: Final = "phase_headroom_watts"
LEGACY_CHARGE_PRICE_BELOW: Final = "charge_price_below"
LEGACY_DISCHARGE_PRICE_ABOVE: Final = "discharge_price_above"
LEGACY_MIN_MARGIN: Final = "min_margin_eur_kwh"
LEGACY_CYCLE_COST: Final = "cycle_cost_eur_kwh"

# Runtime settings, exposed as number/switch entities instead of config options.
SET_RESERVED_ROOM: Final = "reserved_room_w"
SET_MAX_CHARGE_PRICE: Final = "max_charge_price"
SET_DISCHARGE_PRICE_ABOVE: Final = "discharge_price_above"
SET_MIN_EARNINGS: Final = "min_earnings_per_kwh"
SET_TAX: Final = "tax_per_kwh"
SET_PID_KP: Final = "pid_kp"
SET_PID_KI: Final = "pid_ki"
SET_PID_KD: Final = "pid_kd"
SET_PID_START_ERROR: Final = "pid_start_error_w"
SET_PID_STOP_ERROR: Final = "pid_stop_error_w"
SET_MIN_CONTROL_POWER: Final = "min_control_power_w"
SET_NOM_CHARGE_MIN_SURPLUS_W: Final = "nom_charge_min_surplus_w"
SET_NOM_DISCHARGE_MIN_DEMAND_W: Final = "nom_discharge_min_demand_w"
SET_MIN_DISCHARGE_SOC: Final = "min_discharge_soc"
SET_DIRECTION_DELAY: Final = "direction_delay_s"
SET_SOLAR_BLOCK: Final = "solar_block_discharge_w"
SET_WRITEDOWN_WAIT: Final = "writedown_wait_h"
SET_WRITEDOWN_SOC: Final = "writedown_min_soc"
SET_WRITEDOWN_RATE: Final = "writedown_percent_per_day"
SET_MANUAL_TIMEOUT: Final = "manual_timeout_min"
MANUAL_CHARGE: Final = "manual_charge"
MANUAL_DISCHARGE: Final = "manual_discharge"
# Fixed manual plan block (§10.30): one charge and one discharge block, each defined by
# a start hour, a start minute (snapped to 00/15/30/45) and a number of quarters.
# Quarters = 0 means no block of that direction; a new block of the same direction
# replaces the old one, charge and discharge blocks may coexist.
SET_MANUAL_PLAN_CHARGE_HOUR: Final = "manual_plan_charge_hour"
SET_MANUAL_PLAN_CHARGE_MINUTE: Final = "manual_plan_charge_minute"
SET_MANUAL_PLAN_CHARGE_QUARTERS: Final = "manual_plan_charge_quarters"
SET_MANUAL_PLAN_DISCHARGE_HOUR: Final = "manual_plan_discharge_hour"
SET_MANUAL_PLAN_DISCHARGE_MINUTE: Final = "manual_plan_discharge_minute"
SET_MANUAL_PLAN_DISCHARGE_QUARTERS: Final = "manual_plan_discharge_quarters"
MANUAL_PLAN_SETTING_KEYS: Final = (
    SET_MANUAL_PLAN_CHARGE_HOUR,
    SET_MANUAL_PLAN_CHARGE_MINUTE,
    SET_MANUAL_PLAN_CHARGE_QUARTERS,
    SET_MANUAL_PLAN_DISCHARGE_HOUR,
    SET_MANUAL_PLAN_DISCHARGE_MINUTE,
    SET_MANUAL_PLAN_DISCHARGE_QUARTERS,
)
MANUAL_PLAN_CANCEL: Final = "manual_plan_cancel"
# §10.30: when on, a manual block repeats daily at its start time; when off (default)
# it fires once at the next occurrence and is consumed afterwards.
SET_MANUAL_PLAN_REPEAT: Final = "manual_plan_repeat"
SET_DISCHARGE_OFFSET: Final = "discharge_offset_w"
SET_EXPORT_INCLUDES_TAX: Final = "export_includes_tax"
SET_CONTROL_ENABLED: Final = "control_enabled"
SET_PLANNER_OVERRIDE: Final = "planner_override_enabled"
SET_POWERSAVE_ENABLED: Final = "powersave_enabled"
SET_SOLAR_ML_PLANNER: Final = "solar_ml_planner_enabled"
SET_CAPACITY_CORRECTION: Final = "capacity_correction_enabled"
SET_PLAN_FREEZE_QUARTERS: Final = "plan_freeze_quarters"
SET_PLAN_INTERVAL_S: Final = "plan_interval_s"
SET_DEBUG_SNAPSHOT_HOURS: Final = "debug_snapshot_hours"
DEBUG_SNAPSHOT_SWITCH: Final = "debug_snapshot"
SET_POWERSAVE_COOLDOWN: Final = "powersave_cooldown_min"
SET_POWERSAVE_LEAD: Final = "powersave_lead_min"
SET_POWERSAVE_INTERVAL: Final = "powersave_maintenance_interval_h"
SET_POWERSAVE_DURATION: Final = "powersave_maintenance_duration_min"
SET_POWERSAVE_MIN_SOC: Final = "powersave_min_soc"

# The two writable tracker values, also exposed as numbers.
TRACK_EARNED_TOTAL: Final = "earned_total"
TRACK_CYCLES_TOTAL: Final = "cycles_total"
TRACK_STORED_VALUE: Final = "stored_energy_value"

PV_POWER_ENTITIES: Final = (CONF_PV_POWER, CONF_PV_POWER_2, CONF_PV_POWER_3)
PHASE_POWER_ENTITIES: Final = (CONF_GRID_POWER_L1, CONF_GRID_POWER_L2, CONF_GRID_POWER_L3)
CONTROL_ENTITIES: Final = (
    CONF_CHARGE_ENABLE,
    CONF_CHARGE_POWER,
    CONF_DISCHARGE_ENABLE,
    CONF_DISCHARGE_POWER,
)
# Configured input/actuator entities whose recorder history goes into a debug snapshot (§10.22).
DEBUG_HISTORY_CONF_KEYS: Final = (
    *PHASE_POWER_ENTITIES,
    CONF_BATTERY_SOC,
    CONF_ELECTRICITY_PRICE,
    CONF_PRICE_FORECAST,
    *PV_POWER_ENTITIES,
    CONF_BATTERY_POWER,
    CONF_HOUSE_POWER,
    CONF_HEATPUMP_POWER,
    CONF_INVERTER_POWER,
    *CONTROL_ENTITIES,
)
# Entity-id prefixes of this integration, included in a debug snapshot even for history.
DEBUG_ENTITY_PREFIXES: Final = (
    "sensor.kelder_nexus_controller_",
    "number.kelder_nexus_controller_",
    "switch.kelder_nexus_controller_",
)
MAX_BATTERY_POWER_W: Final = 10_000
DEFAULT_FUSE_LIMIT_A: Final = 25
# Defaults follow the offline simulation of May-October data; see sim/closed_loop.py.
# Min earnings default is 0.10 EUR/kWh (the former margin 0.12 + wear 0.08 = 0.20 was too strict).
SETTING_DEFAULTS: Final[dict[str, float | bool]] = {
    SET_RESERVED_ROOM: 500.0,
    SET_MAX_CHARGE_PRICE: 0.15,
    SET_DISCHARGE_PRICE_ABOVE: 0.0,
    SET_MIN_EARNINGS: 0.10,
    SET_TAX: 0.11,
    # Conservative until tuned on the real inverter: the offline sim assumed an ideal plant.
    SET_PID_KP: 0.5,
    SET_PID_KI: 0.0,
    SET_PID_KD: 0.0,
    SET_PID_START_ERROR: 15.0,
    SET_PID_STOP_ERROR: 8.0,
    SET_MIN_CONTROL_POWER: 200.0,
    SET_NOM_CHARGE_MIN_SURPLUS_W: 0.0,
    SET_NOM_DISCHARGE_MIN_DEMAND_W: 0.0,
    SET_DISCHARGE_OFFSET: 50.0,
    SET_MIN_DISCHARGE_SOC: 10.0,
    SET_DIRECTION_DELAY: 75.0,
    SET_SOLAR_BLOCK: 10_000.0,
    SET_WRITEDOWN_WAIT: 24.0,
    SET_WRITEDOWN_SOC: 50.0,
    SET_WRITEDOWN_RATE: 33.0,
    SET_MANUAL_TIMEOUT: 30.0,
    SET_MANUAL_PLAN_CHARGE_HOUR: 0.0,
    SET_MANUAL_PLAN_CHARGE_MINUTE: 0.0,
    SET_MANUAL_PLAN_CHARGE_QUARTERS: 0.0,
    SET_MANUAL_PLAN_DISCHARGE_HOUR: 0.0,
    SET_MANUAL_PLAN_DISCHARGE_MINUTE: 0.0,
    SET_MANUAL_PLAN_DISCHARGE_QUARTERS: 0.0,
    SET_MANUAL_PLAN_REPEAT: False,
    SET_EXPORT_INCLUDES_TAX: False,
    SET_CONTROL_ENABLED: False,
    SET_PLANNER_OVERRIDE: True,
    SET_POWERSAVE_ENABLED: False,
    SET_SOLAR_ML_PLANNER: True,
    SET_CAPACITY_CORRECTION: True,
    SET_PLAN_FREEZE_QUARTERS: 12,
    SET_PLAN_INTERVAL_S: 900,
    SET_DEBUG_SNAPSHOT_HOURS: 48,
    SET_POWERSAVE_COOLDOWN: 10.0,
    SET_POWERSAVE_LEAD: 5.0,
    SET_POWERSAVE_INTERVAL: 24.0,
    SET_POWERSAVE_DURATION: 30.0,
    SET_POWERSAVE_MIN_SOC: 8.0,
}
DEFAULT_STORED_VALUE: Final = 0.10
# Usable capacity of the 20 kWh Nexus module (nominal 20.48 kWh); configurable via
# CONF_BATTERY_CAPACITY as the first field of the config/options flow.
DEFAULT_BATTERY_CAPACITY_KWH: Final = 20.48
# Auto-tracked capacity correction: EMA of the measured factor per finished committed
# DISCHARGE quarter (§10.29 — discharge only, from actual battery energy, not planned
# power). Effective planning capacity = configured / factor; the factor is clamped to
# ±10 % (0.9..1.1) so a few bad samples cannot run away — at the bound the user should
# reconfigure the actual battery size instead.
CAPACITY_FACTOR_MIN: Final = 0.9
CAPACITY_FACTOR_MAX: Final = 1.1
CAPACITY_FACTOR_SAMPLE_MIN: Final = 0.5
CAPACITY_FACTOR_SAMPLE_MAX: Final = 1.5
CAPACITY_CORRECTION_ALPHA: Final = 0.3
CAPACITY_SAMPLE_MIN_SOC_DELTA_PCT: Final = 0.5
CAPACITY_SAMPLE_MIN_DISCHARGE_KWH: Final = 0.5
# Bump when the sample definition changes; the persisted factor is reset to 1.0 once.
CAPACITY_SAMPLE_VERSION: Final = 2
ONE_WAY_EFFICIENCY: Final = 0.97
ROUND_TRIP_EFFICIENCY: Final = ONE_WAY_EFFICIENCY**2
PID_INTEGRAL_LIMIT_WS: Final = 5_000.0
PID_FILTER_ALPHA: Final = 1.0
DEFAULT_SAMPLE_INTERVAL_S: Final = 10.0
MIN_CHARGE_POWER_W: Final = 500.0
STORAGE_VERSION: Final = 1
EXPORT_RESERVE_SOC_PCT: Final = 30.0
MIN_SOC_PCT: Final = 7.0
# From 2027-01-01 00:00 local time, energy delivered to the grid is no longer paid
# including tax; the export_includes_tax switch is turned off automatically once.
EXPORT_TAX_AUTO_OFF_DATE: Final = datetime(2027, 1, 1)

INPUT_SENSOR_ENTITIES: Final = (
    *PHASE_POWER_ENTITIES,
    CONF_BATTERY_SOC,
    CONF_ELECTRICITY_PRICE,
)

SENSOR_ENTITIES: Final = (
    *PHASE_POWER_ENTITIES,
    CONF_PV_POWER,
    CONF_BATTERY_SOC,
    CONF_ELECTRICITY_PRICE,
    "max_charge_power",
    "max_discharge_power",
    "price_forecast_points",
    "forecast_lowest_price",
    "forecast_highest_price",
    "price_tax_free",
    "tax_used",
    "cycles_today",
    "earned_today",
    "sample_interval",
    "discharge_threshold",
    "solar_surplus_forecast",
    "control_mode",
    "control_power",
    "control_status",
    "planned_profit",
    "planned_power_now",
)

ENTITY_LABELS: Final = {
    CONF_GRID_POWER_L1: ("grid_power_l1", "W"),
    CONF_GRID_POWER_L2: ("grid_power_l2", "W"),
    CONF_GRID_POWER_L3: ("grid_power_l3", "W"),
    CONF_PV_POWER: ("pv_power", "W"),
    CONF_BATTERY_SOC: ("battery_soc", "%"),
    CONF_ELECTRICITY_PRICE: ("electricity_price", "€/kWh"),
    "max_charge_power": ("max_charge_power", "W"),
    "max_discharge_power": ("max_discharge_power", "W"),
    "price_forecast_points": ("price_forecast_points", None),
    "forecast_lowest_price": ("forecast_lowest_price", "€/kWh"),
    "forecast_highest_price": ("forecast_highest_price", "€/kWh"),
    "shadow_mode": ("shadow_mode", None),
    "shadow_power": ("shadow_power", "W"),
    "shadow_reason": ("shadow_reason", None),
    "price_tax_free": ("price_tax_free", "€/kWh"),
    "tax_used": ("tax_used", "€/kWh"),
    "cycles_today": ("cycles_today", "cycles"),
    "earned_today": ("earned_today", "EUR"),
    "sample_interval": ("sample_interval", "s"),
    "discharge_threshold": ("discharge_threshold", "€/kWh"),
    "solar_surplus_forecast": ("solar_surplus_forecast", "kWh"),
    "control_mode": ("control_mode", None),
    "control_power": ("control_power", "W"),
    "control_status": ("control_status", None),
    "planned_profit": ("planned_profit", "EUR"),
    "planned_power_now": ("planned_power_now", "W"),
    "powersave_status": ("powersave_status", None),
    "experimental_quarter_plan": ("experimental_quarter_plan", None),
    "demand_forecast": ("demand_forecast", "kWh"),
    "solar_forecast": ("solar_forecast", "kWh"),
    "solar_forecast_now": ("solar_forecast_now", "W"),
    "solar_ml_forecast_now": ("solar_ml_forecast_now", "W"),
    "heatpump_forecast": ("heatpump_forecast", "kWh"),
    "demand_forecast_now": ("demand_forecast_now", "W"),
    "demand_temp_forecast": ("demand_temp_forecast", "°C"),
    "demand_temp_actual": ("demand_temp_actual", "°C"),
    "capacity_multiplier": ("capacity_multiplier", None),
    "effective_capacity_kwh": ("effective_capacity_kwh", "kWh"),
}

ENTITY_PRECISION: Final = {
    "price_tax_free": 4,
    "tax_used": 4,
    "cycles_today": 2,
    "earned_today": 2,
    "planned_profit": 3,
    "planned_power_now": 0,
    "sample_interval": 1,
    "discharge_threshold": 3,
    "solar_surplus_forecast": 1,
    "demand_forecast": 2,
    "heatpump_forecast": 2,
    "demand_forecast_now": 0,
    "demand_temp_forecast": 1,
    "demand_temp_actual": 1,
    "solar_ml_forecast_now": 0,
}

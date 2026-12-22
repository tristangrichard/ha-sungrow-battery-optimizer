"""Constants for Sungrow Battery Optimizer."""

from __future__ import annotations

DOMAIN = "sungrow_battery_optimizer"
NAME = "Sungrow Battery Optimizer"

# Sources
CONF_BUY_PRICE_ENTITIES = "buy_price_entities"
CONF_SELL_PRICE_ENTITIES = "sell_price_entities"
CONF_SOLAR_FORECAST_ENTITIES = "solar_forecast_entities"
CONF_HOUSE_LOAD_ENTITY = "house_load_entity"
CONF_EV_POWER_ENTITY = "ev_power_entity"
CONF_SOLAR_POWER_ENTITY = "solar_power_entity"

# Battery
CONF_LEVEL_ENTITY = "battery_level_entity"
CONF_LEVEL_SCALE = "battery_level_scale"
CONF_ENERGY_ENTITY = "battery_energy_entity"
CONF_POWER_ENTITY = "battery_power_entity"
CONF_POWER_SIGN = "battery_power_sign"
CONF_CAPACITY_KWH = "capacity_kwh"
CONF_CAPACITY_ENTITY = "capacity_entity"
CONF_RESERVE_PCT = "reserve_pct"
CONF_MAX_CHARGE_KW = "max_charge_kw"
CONF_MAX_DISCHARGE_KW = "max_discharge_kw"
CONF_MIN_CHARGE_W = "min_charge_w"
CONF_CHARGE_EFFICIENCY = "charge_efficiency"
CONF_DISCHARGE_EFFICIENCY = "discharge_efficiency"

# Planning
CONF_WEAR_COST = "wear_cost_per_kwh"
CONF_NO_DISCHARGE_FROM = "no_discharge_from"
CONF_NO_DISCHARGE_TO = "no_discharge_to"
CONF_DISCHARGE_WINDOWS = "discharge_window_entities"
CONF_WEEKEND_WINDOWS = "weekend_discharge_window_entities"
CONF_WEEKEND_SCHEDULE = "weekend_schedule_entity"
CONF_MAIN_FUSE_KW = "main_fuse_kw"
CONF_PEAK_RATIO = "full_charge_peak_ratio"
CONF_NIGHT_END_HOUR = "night_end_hour"
CONF_SOLAR_SAFETY_FACTOR = "solar_safety_factor"
CONF_LOAD_PERCENTILE = "load_percentile"
CONF_FALLBACK_LOAD_KW = "fallback_load_kw"
CONF_EV_THRESHOLD_W = "ev_threshold_w"
CONF_EXPORT_LIMIT_BELOW = "export_limit_below_price"

# Existing helpers to keep in step (all optional)
CONF_HELPER_START = "next_charge_start_helper"
CONF_HELPER_END = "next_charge_end_helper"
CONF_HELPER_TARGET = "target_level_helper"
CONF_GRID_CHARGING_ENTITY = "grid_charging_entity"
CONF_CONTROL_ENTITY = "control_entity"
CONF_CONTROL_ON_OPTION = "control_on_option"
CONF_CONTROL_OFF_OPTION = "control_off_option"

# Inverter
CONF_ADAPTER = "adapter"
ADAPTER_SUNGROW = "sungrow"
ADAPTER_GENERIC = "generic"
CONF_EMS_MODE_ENTITY = "ems_mode_entity"
CONF_FORCED_CMD_ENTITY = "forced_cmd_entity"
CONF_FORCED_POWER_ENTITY = "forced_power_entity"
CONF_MAX_DISCHARGE_ENTITY = "max_discharge_entity"
CONF_CHARGE_ENTITY = "charge_entity"
CONF_CHARGE_OPTION = "charge_option"
CONF_IDLE_OPTION = "idle_option"
CONF_CHARGE_POWER_ENTITY = "charge_power_entity"
CONF_EXPORT_SWITCH_ENTITY = "export_limit_switch_entity"
CONF_EXPORT_LIMIT_ENTITY = "export_limit_entity"
CONF_EXPORT_NORMAL_W = "export_normal_w"

LEVEL_SCALE_USABLE = "usable"  # 0% = reserve, 100% = full
LEVEL_SCALE_ABSOLUTE = "absolute"  # 0% = empty, 100% = full

POWER_SIGN_DISCHARGING = "discharging"  # positive while discharging
POWER_SIGN_CHARGING = "charging"  # positive while charging

SUNGROW_DEFAULTS = {
    CONF_EMS_MODE_ENTITY: "select.ems_mode",
    CONF_FORCED_CMD_ENTITY: "select.battery_forced_charge_discharge",
    CONF_FORCED_POWER_ENTITY: "number.battery_forced_charge_discharge_power",
    CONF_MAX_DISCHARGE_ENTITY: "number.battery_max_discharge_power",
    CONF_EXPORT_SWITCH_ENTITY: "switch.export_power_limit",
    CONF_EXPORT_LIMIT_ENTITY: "number.export_power_limit",
}
SUNGROW_EMS_FORCED = "Forced mode"
SUNGROW_EMS_SELF = "Self-consumption mode (default)"
SUNGROW_CMD_CHARGE = "Forced charge"
SUNGROW_CMD_STOP = "Stop (default)"
# The Sungrow Modbus integration's dropdowns hold these where the YAML package's hold the above.
SUNGROW_OPTION_KEYS = {
    SUNGROW_EMS_FORCED: "forced",
    SUNGROW_EMS_SELF: "self_consumption",
    SUNGROW_CMD_CHARGE: "charge",
    SUNGROW_CMD_STOP: "stop",
}

DEFAULTS = {
    CONF_LEVEL_SCALE: LEVEL_SCALE_ABSOLUTE,
    CONF_POWER_SIGN: POWER_SIGN_DISCHARGING,
    CONF_CAPACITY_KWH: 10.0,
    CONF_RESERVE_PCT: 10.0,
    CONF_MAX_CHARGE_KW: 5.0,
    CONF_MAX_DISCHARGE_KW: 5.0,
    CONF_MIN_CHARGE_W: 1000,
    CONF_CHARGE_EFFICIENCY: 0.94,
    CONF_DISCHARGE_EFFICIENCY: 0.95,
    CONF_WEAR_COST: 0.1,
    CONF_PEAK_RATIO: 2.0,
    CONF_NIGHT_END_HOUR: 6,
    CONF_SOLAR_SAFETY_FACTOR: 0.75,
    CONF_LOAD_PERCENTILE: 60,
    CONF_FALLBACK_LOAD_KW: 1.0,
    CONF_EV_THRESHOLD_W: 10,
    CONF_EXPORT_LIMIT_BELOW: 0.02,
    CONF_EXPORT_NORMAL_W: 8000,
    CONF_ADAPTER: ADAPTER_SUNGROW,
}

STORAGE_VERSION = 1
OLD_LOAD_PERCENTILE = 90  # the default before config entry version 1.2
HISTORY_DAYS = 14
LOAD_WINDOW_QUARTERS = 2

DECISION_LOG_MAX = 48

SERVICE_PLAN_NOW = "plan_now"
SERVICE_ENABLE_CONTROL = "enable_control"
SERVICE_DISABLE_CONTROL = "disable_control"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"

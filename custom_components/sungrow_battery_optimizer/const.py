"""Constants for Sungrow Battery Optimizer."""

from __future__ import annotations

DOMAIN = "sungrow_battery_optimizer"
NAME = "Sungrow Battery Optimizer"
DEFAULT_TITLE = "Battery Optimizer"  # what a new planner is called, whatever the inverter

# Sources
CONF_BUY_PRICE_ENTITIES = "buy_price_entities"
CONF_SELL_PRICE_ENTITIES = "sell_price_entities"
CONF_SOLAR_FORECAST_ENTITIES = "solar_forecast_entities"
CONF_HOUSE_LOAD_ENTITY = "house_load_entity"
CONF_EV_POWER_ENTITY = "ev_power_entity"
CONF_LOAD_INCLUDES_EV = "house_load_includes_ev"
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
CONF_SOLAR_SAFETY_FACTOR = "solar_safety_factor"
CONF_LOAD_PERCENTILE = "load_percentile"
CONF_FALLBACK_LOAD_KW = "fallback_load_kw"
CONF_EV_THRESHOLD_W = "ev_threshold_w"
CONF_EXPORT_LIMIT_BELOW = "export_limit_below_price"

# Inverter
CONF_ADAPTER = "adapter"
ADAPTER_SUNGROW = "sungrow"
ADAPTER_FOXESS = "foxess"
ADAPTER_HUAWEI = "huawei"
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
CONF_MAX_SOC_ENTITY = "max_soc_entity"
CONF_WORK_MODE_ENTITY = "work_mode_entity"
CONF_DISCHARGE_CURRENT_ENTITY = "max_discharge_current_entity"
CONF_VOLTAGE_ENTITY = "battery_voltage_entity"
CONF_CHARGE_STATUS_ENTITY = "charge_status_entity"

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

FOXESS_CHARGE = "Force Charge"
FOXESS_SELF_USE = "Self Use"

HUAWEI_SOLAR = "huawei_solar"  # the Huawei Solar integration's domain
HUAWEI_CHARGE = "forcible_charge"  # its services
HUAWEI_STOP = "stop_forcible_charge"

DEFAULTS = {
    CONF_LOAD_INCLUDES_EV: True,
    CONF_LEVEL_SCALE: LEVEL_SCALE_ABSOLUTE,
    CONF_POWER_SIGN: POWER_SIGN_DISCHARGING,
    CONF_CAPACITY_KWH: 10.0,
    CONF_RESERVE_PCT: 10.0,
    CONF_MAX_CHARGE_KW: 5.0,
    CONF_MAX_DISCHARGE_KW: 5.0,
    CONF_MIN_CHARGE_W: 1000,
    CONF_CHARGE_EFFICIENCY: 0.94,
    CONF_DISCHARGE_EFFICIENCY: 0.95,
    CONF_SOLAR_SAFETY_FACTOR: 0.75,
    CONF_LOAD_PERCENTILE: 60,
    CONF_FALLBACK_LOAD_KW: 1.0,
    CONF_EV_THRESHOLD_W: 10,
    CONF_EXPORT_LIMIT_BELOW: 0.02,
    CONF_ADAPTER: ADAPTER_SUNGROW,
}

STORAGE_VERSION = 1
OLD_WEAR_COST = 0.1  # the default in any currency, before config entry version 1.6
OLD_LOAD_PERCENTILE = 90  # the default before config entry version 1.2
# Links to the user's own helpers, dropped in config entry version 1.3.
OLD_HELPER_OPTIONS = (
    "next_charge_start_helper",
    "next_charge_end_helper",
    "target_level_helper",
    "grid_charging_entity",
    "control_entity",
    "control_on_option",
    "control_off_option",
)
# The rule that filled the battery by a fixed hour, dropped in config entry version 1.4.
OLD_FULL_BY_MORNING_OPTIONS = ("full_charge_peak_ratio", "night_end_hour")
# The limit export went back to, dropped in 1.5: the inverter's own value is read and restored.
OLD_EXPORT_NORMAL_W = "export_normal_w"
HISTORY_DAYS = 14
LOAD_WINDOW_QUARTERS = 2

DECISION_LOG_MAX = 48

SERVICE_PLAN_NOW = "plan_now"
SERVICE_ENABLE_CONTROL = "enable_control"
SERVICE_DISABLE_CONTROL = "disable_control"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"

"""Config and options flow."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.sungrow_battery_optimizer.const import DOMAIN

PRICES = {"prices": [{"start": "2026-12-10T00:00:00+01:00", "price": 1.0}]}

SOURCES = {"buy_price_entities": ["sensor.price"], "house_load_entity": "sensor.load_power"}
BATTERY = {
    "battery_level_entity": "sensor.battery_level",
    "battery_level_scale": "usable",
    "capacity_kwh": 9.6,
    "reserve_pct": 10,
    "max_charge_kw": 4.5,
    "max_discharge_kw": 4.5,
    "min_charge_w": 1000,
    "charge_efficiency": 0.94,
    "discharge_efficiency": 0.95,
}
PLANNING = {
    "wear_cost_per_kwh": 0.1,
    "no_discharge_from": "10:00:00",
    "no_discharge_to": "16:00:00",
    "full_charge_peak_ratio": 2,
    "night_end_hour": 6,
    "solar_safety_factor": 0.75,
    "load_percentile": 90,
    "fallback_load_kw": 1.0,
    "ev_threshold_w": 10,
    "export_limit_below_price": 0,
}


async def test_full_flow_sungrow(hass: HomeAssistant):
    hass.states.async_set("sensor.price", "1", PRICES)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"name": "Home battery", "adapter": "sungrow"})
    assert r["step_id"] == "sources"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], SOURCES)
    assert r["step_id"] == "battery"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], PLANNING)
    assert r["step_id"] == "inverter"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["step_id"] == "helpers"
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"],
        {
            "next_charge_start_helper": "input_datetime.next_charge_from_grid",
            "control_entity": "input_select.battery_controller",
            "control_on_option": "Optimiser",
            "control_off_option": "Rules",
        },
    )
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["title"] == "Home battery"
    assert r["options"]["control_on_option"] == "Optimiser"
    assert r["options"]["max_discharge_entity"] == "number.battery_max_discharge_power"
    assert r["options"]["no_discharge_from"] == "10:00:00"


async def test_rejects_entities_without_prices(hass: HomeAssistant):
    hass.states.async_set("sensor.price", "1")
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"name": "B", "adapter": "generic"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], SOURCES)
    assert r["errors"] == {"buy_price_entities": "no_prices"}


async def test_generic_select_needs_options(hass: HomeAssistant):
    hass.states.async_set("sensor.price", "1", PRICES)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"name": "B", "adapter": "generic"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], SOURCES)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], PLANNING)
    inverter = {"charge_entity": "select.mode", "max_discharge_entity": "number.max_discharge"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], inverter)
    assert r["errors"] == {"charge_option": "options_needed"}
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {**inverter, "charge_option": "Charge", "idle_option": "Auto"}
    )
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"control_entity": "input_select.x"})
    assert r["errors"] == {"control_on_option": "options_needed"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.CREATE_ENTRY


async def test_options_flow_changes_and_clears(hass: HomeAssistant):
    hass.states.async_set("sensor.price", "1", PRICES)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"name": "B", "adapter": "sungrow"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], SOURCES)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], PLANNING)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    entry = r["result"]
    await hass.async_block_till_done()

    r = await hass.config_entries.options.async_init(entry.entry_id)
    assert r["step_id"] == "init"
    r = await hass.config_entries.options.async_configure(r["flow_id"], SOURCES)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {**BATTERY, "reserve_pct": 15})
    planning = {k: v for k, v in PLANNING.items() if not k.startswith("no_discharge")}
    r = await hass.config_entries.options.async_configure(r["flow_id"], planning)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {})
    assert r["step_id"] == "helpers"
    r = await hass.config_entries.options.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["reserve_pct"] == 15
    assert "no_discharge_from" not in entry.options

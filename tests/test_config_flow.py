"""Config and options flow."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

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


def set_entities(hass: HomeAssistant) -> None:
    """The entities the flows below pick, so the existence checks pass."""
    hass.states.async_set("sensor.price", "1", PRICES)
    hass.states.async_set("sensor.load_power", "500", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.battery_level", "55", {"unit_of_measurement": "%"})
    for e in (
        "select.ems_mode",
        "select.battery_forced_charge_discharge",
        "number.battery_forced_charge_discharge_power",
        "number.battery_max_discharge_power",
        "switch.export_power_limit",
        "number.export_power_limit",
        "number.max_discharge",
        "input_datetime.battery_charge_start",
        "input_datetime.battery_charge_end",
    ):
        hass.states.async_set(e, "1")
    hass.states.async_set("select.mode", "Auto", {"options": ["Charge", "Auto", "Discharge"]})
    hass.states.async_set("input_select.battery_mode", "Manual", {"options": ["Manual", "Optimizer"]})


async def battery_step(hass: HomeAssistant, adapter: str = "generic"):
    """A new flow, at the battery step."""
    set_entities(hass)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"name": "B", "adapter": adapter})
    return await hass.config_entries.flow.async_configure(r["flow_id"], SOURCES)


async def test_full_flow_sungrow(hass: HomeAssistant):
    set_entities(hass)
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
            "next_charge_start_helper": "input_datetime.battery_charge_start",
            "control_entity": "input_select.battery_mode",
            "control_on_option": "Optimizer",
            "control_off_option": "Manual",
        },
    )
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["title"] == "Home battery"
    assert r["options"]["control_on_option"] == "Optimizer"
    assert r["options"]["max_discharge_entity"] == "number.battery_max_discharge_power"
    assert r["options"]["no_discharge_from"] == "10:00:00"


async def test_rejects_entities_without_prices(hass: HomeAssistant):
    hass.states.async_set("sensor.price", "1")
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"name": "B", "adapter": "generic"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], SOURCES)
    assert r["errors"] == {"buy_price_entities": "no_prices"}


async def test_generic_select_needs_options(hass: HomeAssistant):
    set_entities(hass)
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
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"control_entity": "input_select.battery_mode"})
    assert r["errors"] == {"control_on_option": "control_options_needed"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.CREATE_ENTRY


async def test_options_flow_changes_and_clears(hass: HomeAssistant):
    set_entities(hass)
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


async def test_rejects_a_missing_entity(hass: HomeAssistant):
    r = await battery_step(hass)
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {**BATTERY, "battery_level_entity": "sensor.no_such_level"}
    )
    assert r["errors"] == {"battery_level_entity": "entity_not_found"}


async def test_rejects_a_level_that_is_not_a_percentage(hass: HomeAssistant):
    r = await battery_step(hass)
    hass.states.async_set("sensor.battery_level", "6.4", {"unit_of_measurement": "kWh"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    assert r["errors"] == {"battery_level_entity": "level_not_percent"}
    hass.states.async_set("sensor.battery_level", "640", {})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    assert r["errors"] == {"battery_level_entity": "level_not_percent"}
    hass.states.async_set("sensor.battery_level", "unavailable", {"unit_of_measurement": "%"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    assert r["step_id"] == "planning", "an unavailable sensor can't be checked, so it passes"


async def test_rejects_a_capacity_sensor_in_the_wrong_unit_or_below_zero(hass: HomeAssistant):
    r = await battery_step(hass)
    hass.states.async_set("sensor.capacity", "9.6", {"unit_of_measurement": "kW"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {**BATTERY, "capacity_entity": "sensor.capacity"})
    assert r["errors"] == {"capacity_entity": "energy_unit"}
    hass.states.async_set("sensor.capacity", "-2", {"unit_of_measurement": "kWh"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {**BATTERY, "capacity_entity": "sensor.capacity"})
    assert r["errors"] == {"capacity_entity": "negative_value"}


async def test_rejects_numbers_out_of_range(hass: HomeAssistant):
    r = await battery_step(hass)
    for field, value in (("capacity_kwh", -5), ("capacity_kwh", 0), ("reserve_pct", 95), ("charge_efficiency", 1.2)):
        with pytest.raises(InvalidData):
            await hass.config_entries.flow.async_configure(r["flow_id"], {**BATTERY, field: value})


async def test_rejects_a_minimum_charge_above_the_maximum(hass: HomeAssistant):
    r = await battery_step(hass)
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {**BATTERY, "max_charge_kw": 3, "min_charge_w": 3500}
    )
    assert r["errors"] == {"min_charge_w": "min_charge_above_max"}


@pytest.mark.parametrize(
    ("change", "errors"),
    [
        ({"no_discharge_to": None}, {"no_discharge_to": "window_needs_both"}),
        ({"no_discharge_from": None}, {"no_discharge_from": "window_needs_both"}),
        ({"no_discharge_to": "10:00:00"}, {"no_discharge_to": "window_empty"}),
        ({"night_end_hour": 6.5}, {"night_end_hour": "whole_hour"}),
    ],
)
async def test_rejects_planning_settings_that_dont_fit_together(hass: HomeAssistant, change, errors):
    r = await battery_step(hass)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    planning = {k: v for k, v in {**PLANNING, **change}.items() if v is not None}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], planning)
    assert r["errors"] == errors


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({"charge_option": "Charge", "idle_option": "Charge"}, "options_same"),
        ({"charge_option": "Charging", "idle_option": "Auto"}, "option_unknown"),
    ],
)
async def test_rejects_select_options_that_dont_work(hass: HomeAssistant, options, error):
    r = await battery_step(hass)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], PLANNING)
    inverter = {"charge_entity": "select.mode", "max_discharge_entity": "number.max_discharge", **options}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], inverter)
    assert r["errors"] == {"charge_option": error}


async def test_rejects_control_options_the_select_doesnt_have(hass: HomeAssistant):
    r = await battery_step(hass, "sungrow")
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], PLANNING)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    helpers = {
        "control_entity": "input_select.battery_mode",
        "control_on_option": "Automatic",
        "control_off_option": "Manual",
    }
    r = await hass.config_entries.flow.async_configure(r["flow_id"], helpers)
    assert r["errors"] == {"control_on_option": "option_unknown"}
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"],
        {
            "next_charge_start_helper": "input_datetime.battery_charge_start",
            "next_charge_end_helper": "input_datetime.battery_charge_start",
        },
    )
    assert r["errors"] == {"next_charge_end_helper": "same_entity"}


async def test_sungrow_needs_its_inverter_entities(hass: HomeAssistant):
    r = await battery_step(hass, "sungrow")
    hass.states.async_remove("select.ems_mode")
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], PLANNING)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["errors"] == {"ems_mode_entity": "entity_not_found"}


def add_inverter(hass: HomeAssistant, name: str) -> None:
    """An inverter of the Sungrow Modbus integration with its discharge schedule."""
    entry = MockConfigEntry(domain="sungrow_modbus")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={("x", name)})
    states = {
        "weekday_discharge_window_1": "16:00-24:00",
        "weekday_discharge_window_2": "00:00-10:00",
        "weekend_discharge_window_1": "00:00-24:00",
        "weekend_discharge_window_2": "00:00-00:00",
        "weekend_discharge": "on",
    }
    for key, value in states.items():
        e = er.async_get(hass).async_get_or_create(
            "binary_sensor" if key == "weekend_discharge" else "sensor",
            "sungrow_modbus",
            f"{name}_{key}",
            suggested_object_id=f"{name}_{key}",
            translation_key=key,
            device_id=device.id,
            config_entry=entry,
        )
        hass.states.async_set(e.entity_id, value)


def suggested(result) -> dict:
    """What the form is filled in with."""
    return {
        str(k): k.description["suggested_value"]
        for k in result["data_schema"].schema
        if k.description and "suggested_value" in k.description
    }


FOUND = {
    "discharge_window_entities": ["sensor.a_weekday_discharge_window_1", "sensor.a_weekday_discharge_window_2"],
    "weekend_discharge_window_entities": ["sensor.a_weekend_discharge_window_1", "sensor.a_weekend_discharge_window_2"],
    "weekend_schedule_entity": "binary_sensor.a_weekend_discharge",
}


TYPED = {"no_discharge_from", "no_discharge_to"}
NO_HOURS = {k: v for k, v in PLANNING.items() if k not in TYPED}


def fields(result) -> set[str]:
    """The fields the form shows."""
    return {str(k) for k in result["data_schema"].schema}


async def options_planning(hass: HomeAssistant, entry):
    """The options flow, at the planning step."""
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], SOURCES)
    return await hass.config_entries.options.async_configure(r["flow_id"], BATTERY)


async def finish_options(hass: HomeAssistant, r, planning: dict) -> None:
    for step in (planning, {}, {}):
        r = await hass.config_entries.options.async_configure(r["flow_id"], step)
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_fills_in_the_inverters_windows_until_they_are_emptied(hass: HomeAssistant):
    set_entities(hass)
    entry = MockConfigEntry(domain=DOMAIN, title="B", options={"adapter": "sungrow", **SOURCES, **BATTERY, **PLANNING})
    entry.add_to_hass(hass)
    r = await options_planning(hass, entry)
    assert not FOUND.keys() & suggested(r).keys(), "nothing to fill in without the integration"
    await finish_options(hass, r, PLANNING)
    assert "discharge_window_entities" not in entry.options

    add_inverter(hass, "a")
    r = await options_planning(hass, entry)
    assert FOUND.items() <= suggested(r).items()
    assert not TYPED & fields(r), "no typed hours next to the inverter's own"
    await finish_options(hass, r, {**NO_HOURS, **FOUND})
    assert FOUND.items() <= entry.options.items()
    assert not TYPED & entry.options.keys(), "the hours typed in before are gone"

    r = await options_planning(hass, entry)
    assert not TYPED & fields(r)
    await finish_options(hass, r, NO_HOURS)
    r = await options_planning(hass, entry)
    assert not FOUND.keys() & suggested(r).keys(), "emptied fields stay empty"
    assert fields(r) >= TYPED, "and the hours can be typed in again"
    await finish_options(hass, r, PLANNING)
    assert entry.options["no_discharge_from"] == "10:00:00"


async def test_picking_windows_by_hand_drops_the_typed_hours(hass: HomeAssistant):
    set_entities(hass)
    hass.states.async_set("sensor.my_window", "16:00-24:00")
    entry = MockConfigEntry(domain=DOMAIN, title="B", options={"adapter": "sungrow", **SOURCES, **BATTERY, **PLANNING})
    entry.add_to_hass(hass)
    r = await options_planning(hass, entry)
    assert fields(r) >= TYPED
    await finish_options(hass, r, {**PLANNING, "discharge_window_entities": ["sensor.my_window"]})
    assert entry.options["discharge_window_entities"] == ["sensor.my_window"]
    assert not TYPED & entry.options.keys()


async def test_an_error_keeps_the_same_fields(hass: HomeAssistant):
    add_inverter(hass, "a")
    r = await battery_step(hass, "sungrow")
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    before = fields(r)
    assert not TYPED & before
    wrong = {**NO_HOURS, "weekend_schedule_entity": "binary_sensor.a_weekend_discharge"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], wrong)
    assert r["errors"] and fields(r) == before
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {**NO_HOURS, **FOUND})
    assert r["step_id"] == "inverter"


async def test_fills_in_nothing_with_two_inverters(hass: HomeAssistant):
    add_inverter(hass, "a")
    add_inverter(hass, "b")
    r = await battery_step(hass, "sungrow")
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    assert not FOUND.keys() & suggested(r).keys()


async def test_setup_fills_in_the_inverters_windows(hass: HomeAssistant):
    add_inverter(hass, "a")
    r = await battery_step(hass, "sungrow")
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    assert FOUND.items() <= suggested(r).items()
    r = await battery_step(hass, "generic")
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    assert not FOUND.keys() & suggested(r).keys(), "only for the Sungrow adapter"


@pytest.mark.parametrize(
    ("change", "errors"),
    [
        ({"discharge_window_entities": ["sensor.nope"]}, {"discharge_window_entities": "entity_not_found"}),
        ({"discharge_window_entities": ["sensor.load_power"]}, {"discharge_window_entities": "not_a_window"}),
        (
            {"weekend_discharge_window_entities": ["sensor.a_weekend_discharge_window_1"]},
            {"discharge_window_entities": "weekday_windows_needed"},
        ),
        (
            {
                "discharge_window_entities": ["sensor.a_weekday_discharge_window_1"],
                "weekend_schedule_entity": "binary_sensor.a_weekend_discharge",
            },
            {"weekend_discharge_window_entities": "weekend_windows_needed"},
        ),
    ],
)
async def test_rejects_windows_that_dont_work(hass: HomeAssistant, change, errors):
    add_inverter(hass, "a")
    r = await battery_step(hass)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], BATTERY)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {**PLANNING, **change})
    assert r["errors"] == errors

"""FoxESS inverters through the FoxESS - Modbus integration: setup, discovery and control."""

from __future__ import annotations

from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.sungrow_battery_optimizer.adapters import (
    FoxessAdapter,
    GenericAdapter,
    SungrowAdapter,
    make_adapter,
)
from custom_components.sungrow_battery_optimizer.const import DOMAIN
from custom_components.sungrow_battery_optimizer.discovery import (
    find_battery,
    find_controls,
    find_sources,
    find_windows,
)

from .test_config_flow import BATTERY, PLANNING, PRICES, suggested
from .test_init import OPTIONS, hass_tz, set_states  # noqa: F401

KW = {"unit_of_measurement": "kW", "device_class": "power"}
AMPS = {"unit_of_measurement": "A", "device_class": "current", "min": 0, "max": 50}
VOLTS = {"unit_of_measurement": "V", "device_class": "voltage"}
PERCENT = {"unit_of_measurement": "%", "device_class": "battery"}
MODES = {"options": ["Self Use", "Feed-in First", "Back-up", "Force Charge", "Force Discharge"]}

# As the integration makes them: the key is the end of the unique ID, and there is no translation key.
FOXESS = {
    "sensor.load_power": ("0.8", KW),
    "sensor.pv_power_now": ("0", KW),
    "sensor.battery_soc": ("55", PERCENT),
    "sensor.invbatpower": ("0", KW),
    "sensor.invbatvolt": ("200", VOLTS),
    "sensor.max_discharge_current": ("25", AMPS),
    "sensor.max_soc": ("100", PERCENT),
    "select.work_mode": ("Self Use", MODES),
    "number.force_charge_power": ("5", {**KW, "min": 0, "max": 5}),
    "number.force_discharge_power": ("5", {**KW, "min": 0, "max": 5}),
    "number.max_charge_current": ("25", AMPS),
    "number.max_discharge_current": ("25", AMPS),
    "number.min_soc": ("10", PERCENT),
    "number.min_soc_on_grid": ("15", PERCENT),
    "number.max_soc": ("100", PERCENT),
    "number.export_power_limit": ("8000", {"unit_of_measurement": "W"}),
}
INVERTER = {
    "work_mode_entity": "select.work_mode",
    "charge_power_entity": "number.force_charge_power",
    "max_discharge_current_entity": "number.max_discharge_current",
    "battery_voltage_entity": "sensor.invbatvolt",
    "export_limit_entity": "number.export_power_limit",
    "max_soc_entity": "number.max_soc",
}


def add_foxess(hass: HomeAssistant, prefix: str = "", entities=None, ids: str | None = None) -> None:
    """An inverter, with the prefix the user gave it and entity IDs that may have been renamed since."""
    entry = MockConfigEntry(domain="foxess_modbus")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={("x", prefix)})
    for name, (state, attrs) in (entities or FOXESS).items():
        domain, key = name.split(".")
        e = er.async_get(hass).async_get_or_create(
            domain,
            "foxess_modbus",
            f"foxess_modbus_{prefix}_{key}" if prefix else f"foxess_modbus_{key}",
            suggested_object_id="_".join(x for x in (prefix if ids is None else ids, key) if x),
            config_entry=entry,
            device_id=device.id,
        )
        hass.states.async_set(e.entity_id, state, attrs)


# ---- discovery ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("prefix", "ids", "p"), [("", None, ""), ("roof", None, "roof_"), ("My Fox", "attic", "attic_")]
)
async def test_finds_the_entities_with_any_prefix(hass: HomeAssistant, prefix, ids, p):
    add_foxess(hass, prefix, ids=ids)
    assert find_battery(hass, "foxess") == {
        "battery_level_entity": f"sensor.{p}battery_soc",
        "battery_level_scale": "absolute",
        "battery_power_entity": f"sensor.{p}invbatpower",
        "battery_power_sign": "discharging",
        "reserve_pct": 15,
    }
    assert find_controls(hass, "foxess") == {k: v.replace(".", f".{p}") for k, v in INVERTER.items()}
    assert find_sources(hass, "foxess") == {
        "house_load_entity": f"sensor.{p}load_power",
        "solar_power_entity": f"sensor.{p}pv_power_now",
    }
    assert find_windows(hass, "foxess") == {}


async def test_finds_the_only_battery_of_an_h3_pro(hass: HomeAssistant):
    h3 = {k: v for k, v in FOXESS.items() if k not in ("sensor.battery_soc", "sensor.invbatvolt")}
    h3 |= {"sensor.battery_soc_1": ("55", PERCENT), "sensor.battery_soc_2": ("unknown", PERCENT)}
    add_foxess(hass, "h3", {**h3, "sensor.invbatvolt_1": ("400", VOLTS)})
    assert find_battery(hass, "foxess")["battery_level_entity"] == "sensor.h3_battery_soc_1"
    assert find_controls(hass, "foxess")["battery_voltage_entity"] == "sensor.h3_invbatvolt_1"
    hass.states.async_set("sensor.h3_battery_soc_2", "40", PERCENT)
    assert "battery_level_entity" not in find_battery(hass, "foxess"), "two batteries"


async def test_leaves_two_inverters_to_the_user(hass: HomeAssistant):
    add_foxess(hass, "a")
    add_foxess(hass, "b")
    assert find_battery(hass, "foxess") == find_controls(hass, "foxess") == find_sources(hass, "foxess") == {}


async def test_each_inverter_only_finds_its_own(hass: HomeAssistant):
    add_foxess(hass, "roof")
    assert find_battery(hass, "sungrow") == find_battery(hass, "generic") == {}
    assert find_controls(hass, "sungrow")["ems_mode_entity"] == "select.ems_mode"


# ---- setup --------------------------------------------------------------------------------


async def test_setup_lists_the_inverters_with_sungrow_first(hass: HomeAssistant):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    adapter, name = r["data_schema"].schema
    assert (adapter, name) == ("adapter", "name")
    assert adapter.default() == "sungrow"
    config = r["data_schema"].schema[adapter].config
    assert config["options"] == ["sungrow", "foxess", "huawei", "generic"] and config["mode"] == "list"


async def to_inverter_step(hass: HomeAssistant):
    hass.states.async_set("sensor.price", "1", PRICES)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"name": "Battery", "adapter": "foxess"})
    sources = {"buy_price_entities": ["sensor.price"], "house_load_entity": "sensor.load_power"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], sources)
    battery = {**BATTERY, "battery_level_entity": "sensor.battery_soc", "battery_level_scale": "absolute"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], battery)
    return await hass.config_entries.flow.async_configure(r["flow_id"], PLANNING)


async def test_full_flow(hass: HomeAssistant):
    add_foxess(hass)
    r = await to_inverter_step(hass)
    assert r["step_id"] == "inverter"
    assert {str(k) for k in r["data_schema"].schema} == INVERTER.keys()
    optional = {k: INVERTER[k] for k in ("export_limit_entity", "max_soc_entity")}
    assert suggested(r) == optional
    r = await hass.config_entries.flow.async_configure(r["flow_id"], optional)
    assert r["type"] is FlowResultType.CREATE_ENTRY, r
    assert INVERTER.items() <= r["options"].items()
    await hass.async_block_till_done()

    entry = r["result"]
    r = await hass.config_entries.options.async_init(entry.entry_id)
    sources = {"buy_price_entities": ["sensor.price"], "house_load_entity": "sensor.load_power"}
    r = await hass.config_entries.options.async_configure(r["flow_id"], sources)
    r = await hass.config_entries.options.async_configure(
        r["flow_id"], {**BATTERY, "battery_level_entity": "sensor.battery_soc"}
    )
    r = await hass.config_entries.options.async_configure(r["flow_id"], PLANNING)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert "export_limit_entity" not in entry.options, "emptied"
    assert entry.options["work_mode_entity"] == "select.work_mode"


@pytest.mark.parametrize(
    ("entity", "attrs", "errors"),
    [
        ("select.work_mode", {"options": ["Self Use", "Back-up"]}, {"work_mode_entity": "no_force_charge"}),
        ("number.max_discharge_current", KW, {"max_discharge_current_entity": "not_amps"}),
        ("sensor.invbatvolt", KW, {"battery_voltage_entity": "not_volts"}),
    ],
)
async def test_rejects_entities_that_dont_work(hass: HomeAssistant, entity, attrs, errors):
    add_foxess(hass)
    r = await to_inverter_step(hass)
    hass.states.async_set(entity, "1", attrs)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["errors"] == errors


# ---- the adapter --------------------------------------------------------------------------


def pairs(writes) -> list[tuple]:
    return [(w.entity_id, w.value) for w in writes]


async def test_make_adapter(hass: HomeAssistant):
    assert type(make_adapter(hass, {})) is SungrowAdapter
    assert type(make_adapter(hass, {"adapter": "sungrow"})) is SungrowAdapter
    assert type(make_adapter(hass, {"adapter": "foxess"})) is FoxessAdapter
    assert type(make_adapter(hass, {"adapter": "generic"})) is GenericAdapter


async def test_charge_power_in_kw_and_no_more_than_the_number_takes(hass: HomeAssistant):
    add_foxess(hass)
    adapter = FoxessAdapter(hass, INVERTER)
    mode = ("select.work_mode", "Force Charge")
    assert pairs(adapter.charge_writes(2500)) == [("number.force_charge_power", 2.5), mode]
    assert pairs(adapter.charge_writes(9000)) == [("number.force_charge_power", 5), mode]
    hass.states.async_set("number.force_charge_power", "0", {"unit_of_measurement": "W", "max": 5000})
    assert pairs(adapter.charge_writes(2500)) == [("number.force_charge_power", 2500), mode]
    assert pairs(adapter.stop_writes()) == [("select.work_mode", "Self Use")]


async def test_discharge_limit_in_amps(hass: HomeAssistant):
    add_foxess(hass)
    adapter = FoxessAdapter(hass, INVERTER)

    def amps(max_w: int) -> list:
        return [w.value for w in adapter.discharge_writes(max_w)]

    assert amps(1500) == [7.5]
    hass.states.async_set("sensor.invbatvolt", "210", VOLTS)
    assert amps(1500) == [7.5], "the voltage moves all the time: no new write"
    assert amps(1000) == [4.7], "rounded down"
    hass.states.async_set("sensor.invbatvolt", "unavailable", VOLTS)
    assert amps(2100) == [10.0], "the last voltage"
    assert amps(10) == [0.0], "held"


async def test_unknown_voltage_still_holds_but_guesses_no_limit(hass: HomeAssistant):
    add_foxess(hass)
    hass.states.async_set("sensor.invbatvolt", "0", VOLTS)
    adapter = FoxessAdapter(hass, INVERTER)
    assert adapter.discharge_writes(1500) == []
    assert pairs(adapter.discharge_writes(10)) == [("number.max_discharge_current", 0.0)]


async def test_small_numbers_are_compared_closely(hass: HomeAssistant):
    add_foxess(hass)
    adapter = FoxessAdapter(hass, INVERTER)
    amps, power = adapter.same("number.max_discharge_current"), adapter.same("number.force_charge_power")
    assert amps("7.5", 7.5) and amps("0.0", 0.0) and not amps("5", 0.0) and not amps("7.4", 7.5)
    assert power("2.5", 2.5) and not power("5", 2.5)
    assert adapter.same("number.export_power_limit")("8000", 8004)


# ---- in control ---------------------------------------------------------------------------


@pytest.fixture
def sent(hass: HomeAssistant) -> list[tuple]:
    """An inverter that takes what it is sent and reads it back."""
    out: list[tuple] = []
    async_mock_service(hass, "select", "select_option")

    @callback
    def call(event: Event) -> None:
        data = event.data["service_data"]
        entity_id = data.get("entity_id")
        if entity_id in FOXESS:
            value = data.get("option", data.get("value"))
            out.append((entity_id, value))
            hass.states.async_set(entity_id, str(value), hass.states.get(entity_id).attributes)

    hass.bus.async_listen(EVENT_CALL_SERVICE, call)
    return out


async def start(hass: HomeAssistant, **changes) -> MockConfigEntry:
    set_states(hass, **changes)
    for name, (state, attrs) in FOXESS.items():
        hass.states.async_set(name, state, attrs)
    level = str(changes.get("level", 30))
    hass.states.async_set("sensor.battery_soc", level, PERCENT)
    options = {
        **OPTIONS,
        **INVERTER,
        "adapter": "foxess",
        "battery_level_entity": "sensor.battery_soc",
        "battery_level_scale": "absolute",
    }
    entry = MockConfigEntry(domain=DOMAIN, title="Battery", data={}, options=options, version=1, minor_version=7)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def control(hass: HomeAssistant, service: str) -> None:
    await hass.services.async_call(DOMAIN, service, {}, blocking=True)
    await hass.async_block_till_done()


async def test_charges_and_hands_back(hass_tz, sent):  # noqa: F811
    hass = hass_tz
    await start(hass)
    assert sent == [], "shadow mode"
    await control(hass, "enable_control")
    assert [e for e, _ in sent[:2]] == ["number.force_charge_power", "select.work_mode"], "the power first"
    assert 1 <= sent[0][1] <= 4.5
    assert hass.states.get("select.work_mode").state == "Force Charge"
    assert hass.states.get("number.max_discharge_current").state == "0.0"
    await control(hass, "disable_control")
    assert hass.states.get("select.work_mode").state == "Self Use"
    assert float(hass.states.get("number.max_discharge_current").state) == 25


async def test_holds_the_battery_while_the_car_charges_and_restores_it(hass_tz, sent):  # noqa: F811
    hass = hass_tz
    await start(hass, level=100, buy=lambda h: 4.0 if h < 6 else 1.0)
    await control(hass, "enable_control")
    assert sent == [], "nothing to limit"
    hass.states.async_set("sensor.ev_power", "7000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert sent == [("number.max_discharge_current", 0.0)]
    hass.states.async_set("sensor.ev_power", "0", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert sent[1:] == [("number.max_discharge_current", 25)]


async def test_limits_export_with_only_a_number(hass_tz, sent):  # noqa: F811
    hass = hass_tz
    await start(hass, level=50, sell=-0.1, buy=lambda h: 4.0)
    await control(hass, "enable_control")
    assert ("number.export_power_limit", 0) in sent
    await control(hass, "disable_control")
    assert sent[-1] == ("number.export_power_limit", 8000)


def shown(hass: HomeAssistant) -> dict[str, str | float]:
    """What the inverter holds, in everything that is written."""
    out: dict[str, str | float] = {}
    for key, entity_id in INVERTER.items():
        if key != "battery_voltage_entity":
            value = hass.states.get(entity_id).state
            out[entity_id] = value if entity_id.startswith("select.") else float(value)
    return out


@pytest.mark.parametrize("way", ["remove", "remove after a restart", "control off"])
async def test_everything_is_put_back_as_it_was(hass_tz, sent, way):  # noqa: F811
    hass = hass_tz
    entry = await start(hass)
    mode = hass.states.get("select.work_mode")
    hass.states.async_set("select.work_mode", "Feed-in First", mode.attributes)
    hass.states.async_set("number.force_charge_power", "1.2", hass.states.get("number.force_charge_power").attributes)
    before = shown(hass)
    await control(hass, "enable_control")
    assert hass.states.get("select.work_mode").state == "Force Charge"
    assert shown(hass) != before
    if way == "control off":
        await control(hass, "disable_control")
    else:
        if way == "remove after a restart":
            # What the inverter does by itself without Home Assistant is not what it was set to.
            assert await hass.config_entries.async_unload(entry.entry_id)
            hass.states.async_set("select.work_mode", "Back-up", mode.attributes)
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            assert hass.states.get("select.work_mode").state == "Force Charge", "the charge goes on"
        assert await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
    assert shown(hass) == before


async def test_put_back_when_the_charge_ends(hass_tz, sent):  # noqa: F811
    hass = hass_tz
    await start(hass)
    before = shown(hass)
    await control(hass, "enable_control")
    hass.states.async_set("sensor.battery_soc", "100", PERCENT)
    await hass.async_block_till_done()
    after = shown(hass)
    assert after["select.work_mode"] == before["select.work_mode"]
    assert after["number.force_charge_power"] == before["number.force_charge_power"]


async def test_removing_while_a_limit_is_on(hass_tz, sent):  # noqa: F811
    hass = hass_tz
    entry = await start(hass, level=100, sell=-0.1, buy=lambda h: 4.0 if h < 6 else 1.0)
    before = shown(hass)
    await control(hass, "enable_control")
    hass.states.async_set("sensor.ev_power", "7000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    limited = shown(hass)
    assert limited["number.max_discharge_current"] == limited["number.export_power_limit"] == 0
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert shown(hass) == before

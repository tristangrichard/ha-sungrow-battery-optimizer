"""Huawei inverters through the Huawei Solar integration: setup, discovery and control."""

from __future__ import annotations

from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.sungrow_battery_optimizer.adapters import HuaweiAdapter, make_adapter
from custom_components.sungrow_battery_optimizer.const import DOMAIN
from custom_components.sungrow_battery_optimizer.discovery import (
    find_battery,
    find_controls,
    find_sources,
    find_windows,
)

from .test_config_flow import BATTERY, PLANNING, PRICES
from .test_init import OPTIONS, hass_tz, set_states  # noqa: F401

W = {"unit_of_measurement": "W", "device_class": "power"}
KW = {"unit_of_measurement": "kW", "device_class": "power"}
PERCENT = {"unit_of_measurement": "%", "device_class": "battery"}

STATUS = "sensor.batteries_forcible_charge"
DISCHARGE = "number.batteries_maximum_discharging_power"
INVERTER = {"charge_status_entity": STATUS, "max_discharge_entity": DISCHARGE}
# entity ID: (translation key, state, attributes)
BATTERIES = {
    STATUS: ("forcible_charge_summary", "Stopped", {}),
    DISCHARGE: ("storage_maximum_discharging_power", "5000", {**W, "min": 0, "max": 5000}),
    "number.batteries_maximum_charging_power": (
        "storage_maximum_charging_power",
        "5000",
        {**W, "min": 0, "max": 5000},
    ),
    "number.batteries_end_of_discharge_soc": ("storage_discharging_cutoff_capacity", "5.0", PERCENT),
    "number.batteries_end_of_charge_soc": ("storage_charging_cutoff_capacity", "100", {**PERCENT, "min": 90}),
    "sensor.batteries_state_of_capacity": ("storage_state_of_capacity", "55", PERCENT),
    "sensor.batteries_charge_discharge_power": ("storage_charge_discharge_power", "0", W),
    "sensor.batteries_rated_capacity": ("storage_rated_capacity", "10000", {"unit_of_measurement": "Wh"}),
}
SUN2000 = {"sensor.inverter_input_power": ("input_power", "0", W)}
SDONGLE = {"sensor.sdongle_load_power": ("sdongle_load_power", "0.8", KW)}


def add_huawei(hass: HomeAssistant, name: str = "a", *devices: dict) -> str:
    """The integration with its devices. Returns the battery's device ID."""
    entry = MockConfigEntry(domain="huawei_solar")
    entry.add_to_hass(hass)
    ids = []
    for n, entities in enumerate(devices or (BATTERIES, SUN2000, SDONGLE)):
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("huawei_solar", f"{name}{n}")}
        )
        ids.append(device.id)
        for entity_id, (key, state, attrs) in entities.items():
            domain, object_id = entity_id.split(".")
            e = er.async_get(hass).async_get_or_create(
                domain,
                "huawei_solar",
                f"{name}{n}_{key}",
                suggested_object_id=object_id,
                translation_key=key,
                config_entry=entry,
                device_id=device.id,
            )
            hass.states.async_set(e.entity_id, state, attrs)
    return ids[0]


@pytest.fixture
def actions(hass: HomeAssistant) -> list[tuple]:
    """The integration's actions, which show in its status sensor."""
    out: list[tuple] = []

    async def charge(call: ServiceCall) -> None:
        out.append(("charge", dict(call.data)))
        text = f"Charging at {call.data['power']}W for {call.data['duration']} minutes"
        hass.states.async_set(STATUS, text)

    async def stop(call: ServiceCall) -> None:
        out.append(("stop", dict(call.data)))
        hass.states.async_set(STATUS, "Stopped")

    hass.services.async_register("huawei_solar", "forcible_charge", charge)
    hass.services.async_register("huawei_solar", "stop_forcible_charge", stop)
    return out


# ---- discovery ----------------------------------------------------------------------------


async def test_finds_the_entities(hass: HomeAssistant):
    add_huawei(hass)
    assert find_battery(hass, "huawei") == {
        "battery_level_entity": "sensor.batteries_state_of_capacity",
        "battery_level_scale": "absolute",
        "battery_power_entity": "sensor.batteries_charge_discharge_power",
        "battery_power_sign": "charging",
        "capacity_entity": "sensor.batteries_rated_capacity",
        "capacity_kwh": 10.0,
        "reserve_pct": 5,
    }
    assert find_controls(hass, "huawei") == INVERTER, "no highest level: it can't go below 90%"
    assert find_sources(hass, "huawei") == {
        "house_load_entity": "sensor.sdongle_load_power",
        "solar_power_entity": "sensor.inverter_input_power",
    }
    assert find_windows(hass, "huawei") == {}
    assert find_battery(hass, "foxess") == find_battery(hass, "sungrow") == {}


async def test_leaves_two_batteries_to_the_user(hass: HomeAssistant):
    add_huawei(hass, "a")
    add_huawei(hass, "b")
    assert find_battery(hass, "huawei") == find_controls(hass, "huawei") == find_sources(hass, "huawei") == {}


# ---- setup --------------------------------------------------------------------------------


async def to_inverter_step(hass: HomeAssistant):
    hass.states.async_set("sensor.price", "1", PRICES)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"name": "Battery", "adapter": "huawei"})
    sources = {"buy_price_entities": ["sensor.price"], "house_load_entity": "sensor.sdongle_load_power"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], sources)
    battery = {**BATTERY, "battery_level_entity": "sensor.batteries_state_of_capacity"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], battery)
    return await hass.config_entries.flow.async_configure(r["flow_id"], PLANNING)


async def test_full_flow(hass: HomeAssistant, actions):
    add_huawei(hass)
    r = await to_inverter_step(hass)
    assert {str(k) for k in r["data_schema"].schema} == INVERTER.keys()
    wrong = {"charge_status_entity": "sensor.batteries_state_of_capacity"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], wrong)
    assert r["errors"] == {"charge_status_entity": "not_charge_status"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], INVERTER)
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert INVERTER.items() <= r["options"].items()


async def test_needs_elevated_permissions(hass: HomeAssistant):
    add_huawei(hass)
    r = await to_inverter_step(hass)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["errors"] == {"charge_status_entity": "no_forcible_charge"}


# ---- the adapter --------------------------------------------------------------------------


async def test_a_charge_is_sent_once_with_its_time_and_again_when_it_changes(hass: HomeAssistant, actions, freezer):
    battery = add_huawei(hass)
    adapter = make_adapter(hass, {"adapter": "huawei", **INVERTER})
    assert type(adapter) is HuaweiAdapter
    now = int(dt_util.utcnow().timestamp() * 1000)
    adapter.charge_end = now + 60 * 60_000

    async def run(power: int) -> None:
        nonlocal now
        adapter.want(adapter.charge_writes(power))
        assert await adapter.async_apply(now) == []
        now += 60_000

    await run(3000)
    await run(3000)
    await run(3000)
    assert actions == [("charge", {"device_id": battery, "power": 3000, "duration": 65})]
    await run(2000)
    assert actions[1:] == [("charge", {"device_id": battery, "power": 2000, "duration": 65})]
    adapter.charge_end += 30 * 60_000
    await run(2000)
    assert actions[2:] == [("charge", {"device_id": battery, "power": 2000, "duration": 95})], "a later end"
    adapter.charge_end += 48 * 3600_000
    await run(9000)
    assert actions[3:] == [("charge", {"device_id": battery, "power": 5000, "duration": 1440})], "the most it takes"
    adapter.want(adapter.stop_writes())
    await adapter.async_apply(now)
    await adapter.async_apply(now + 60_000)
    assert actions[4:] == [("stop", {"device_id": battery})]


async def test_a_refused_charge_is_tried_again_and_then_reported(hass: HomeAssistant):
    add_huawei(hass)
    tries = []

    async def refuse(call: ServiceCall) -> None:
        tries.append(1)
        raise ValueError("no")

    hass.services.async_register("huawei_solar", "forcible_charge", refuse)
    adapter = HuaweiAdapter(hass, INVERTER)
    adapter.want(adapter.charge_writes(3000))
    warnings = []
    for minute in range(20):
        warnings += await adapter.async_apply(minute * 60_000)
    assert len(tries) > 2
    assert len(warnings) == 1 and "a charge at 3000 W" in warnings[0]


async def test_status_text(hass: HomeAssistant):
    add_huawei(hass)
    adapter = HuaweiAdapter(hass, INVERTER)
    same, charge = adapter.same(STATUS), adapter.charge_writes(3000)[0].value
    assert same("Charging at 3000W for 65 minutes", charge)
    assert not same("Charging at 300W for 65 minutes", charge)
    assert not same("Discharging at 3000W for 65 minutes", charge)
    assert not same("unavailable", charge) and not same("Stopped", charge)
    assert same("Stopped", adapter.stop_writes()[0].value)


async def test_discharge_limit_in_watts(hass: HomeAssistant):
    adapter = HuaweiAdapter(hass, INVERTER)
    assert [(w.entity_id, w.value) for w in adapter.discharge_writes(1500)] == [(DISCHARGE, 1500)]
    assert [w.value for w in adapter.discharge_writes(10)] == [0], "held"


# ---- in control ---------------------------------------------------------------------------


@pytest.mark.parametrize("way", ["remove", "disable_control"])
async def test_charges_and_hands_back(hass_tz, actions, way):  # noqa: F811
    hass = hass_tz
    set_states(hass)
    battery = add_huawei(hass)
    hass.states.async_set("sensor.batteries_state_of_capacity", "30", PERCENT)
    options = {
        **OPTIONS,
        **INVERTER,
        "adapter": "huawei",
        "battery_level_entity": "sensor.batteries_state_of_capacity",
        "battery_level_scale": "absolute",
    }
    entry = MockConfigEntry(domain=DOMAIN, title="Battery", data={}, options=options, version=1, minor_version=7)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert actions == [], "shadow mode"
    limits = []

    @callback
    def number(event: Event) -> None:
        data = event.data["service_data"]
        if data.get("entity_id") == DISCHARGE:
            limits.append(data["value"])
            hass.states.async_set(DISCHARGE, str(data["value"]), hass.states.get(DISCHARGE).attributes)

    hass.bus.async_listen(EVENT_CALL_SERVICE, number)
    await hass.services.async_call(DOMAIN, "enable_control", {}, blocking=True)
    await hass.async_block_till_done()
    [(action, data)] = actions
    assert action == "charge" and data["device_id"] == battery
    left_min = (entry.runtime_data.charge.end - dt_util.utcnow().timestamp() * 1000) / 60_000
    assert data["duration"] == pytest.approx(left_min + 5, abs=1)
    assert 1000 <= data["power"] <= 4500
    assert limits == [0], "the battery is held during a charge"
    if way == "remove":
        assert await hass.config_entries.async_remove(entry.entry_id)
    else:
        await hass.services.async_call(DOMAIN, way, {}, blocking=True)
    await hass.async_block_till_done()
    assert actions[1:] == [("stop", {"device_id": battery})]
    assert limits == [0, 5000], "what it was"

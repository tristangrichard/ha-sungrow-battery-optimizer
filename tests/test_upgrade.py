"""An update must not change an existing setup.

``fixtures/release_0.20.0.json`` was recorded with release 0.20.0: its saved settings and state,
the entities it made, the pages under Configure and every command it sent. The code of today has
to do the same with them. Don't record it again to make a failing test pass: that would hide what
the update does to people's setups.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.sungrow_battery_optimizer.const import DOMAIN
from custom_components.sungrow_battery_optimizer.inverters import INVERTERS

from .test_init import hass_tz, set_states  # noqa: F401

RELEASE = Path(__file__).parent / "fixtures" / "release_0.20.0.json"
COMPONENT = Path(__file__).parents[1] / "custom_components" / DOMAIN
RECORD = "RECORD_RELEASE" in os.environ
STATE = f"{DOMAIN}.existing.state"

COMMON = {
    "buy_price_entities": ["sensor.price"],
    "sell_price_entities": ["sensor.sell"],
    "house_load_entity": "sensor.load_power",
    "house_load_includes_ev": True,
    "ev_power_entity": "sensor.ev_power",
    "battery_level_entity": "sensor.battery_level",
    "battery_level_scale": "usable",
    "battery_power_sign": "discharging",
    "capacity_kwh": 9.6,
    "reserve_pct": 10.0,
    "max_charge_kw": 4.5,
    "max_discharge_kw": 4.5,
    "min_charge_w": 1000,
    "charge_efficiency": 0.94,
    "discharge_efficiency": 0.95,
    "solar_safety_factor": 0.75,
    "load_percentile": 60,
    "fallback_load_kw": 1.0,
    "ev_threshold_w": 10,
    "export_limit_below_price": 0.02,
    "max_soc_entity": "number.battery_max_soc",
    "max_discharge_entity": "number.battery_max_discharge_power",
    "export_limit_switch_entity": "switch.export_power_limit",
    "export_limit_entity": "number.export_power_limit",
}
SETUPS = {
    "sungrow": {
        **COMMON,
        "adapter": "sungrow",
        "ems_mode_entity": "select.ems_mode",
        "forced_cmd_entity": "select.battery_forced_charge_discharge",
        "forced_power_entity": "number.battery_forced_charge_discharge_power",
    },
    "generic": {
        **COMMON,
        "adapter": "generic",
        "charge_entity": "select.mode",
        "charge_option": "Charge",
        "idle_option": "Auto",
        "charge_power_entity": "number.battery_forced_charge_discharge_power",
    },
}
SETUPS["sungrow_integration"] = SETUPS["sungrow"]
KEYS = {
    "select.ems_mode": ("self_consumption", ["self_consumption", "forced", "external_ems", "vpp"]),
    "select.battery_forced_charge_discharge": ("stop", ["stop", "charge", "discharge"]),
}


def inverter(hass: HomeAssistant, setup: str) -> list[list]:
    """An inverter that takes what it is sent. Returns the list its commands end up in."""
    set_states(hass)
    hass.states.async_set("number.battery_max_soc", "100")
    hass.states.async_set("select.mode", "Auto", {"options": ["Charge", "Auto"]})
    if setup == "sungrow_integration":
        for entity_id, (state, options) in KEYS.items():
            hass.states.async_set(entity_id, state, {"options": options})
    async_mock_service(hass, "select", "select_option")
    ours = {v for v in SETUPS[setup].values() if isinstance(v, str) and v.startswith(("number.", "select.", "switch."))}
    sent: list[list] = []

    @callback
    def call(event: Event) -> None:
        data = event.data["service_data"]
        entity_id = data.get("entity_id")
        entity_id = entity_id[0] if isinstance(entity_id, list) else entity_id
        if entity_id not in ours:
            return
        service = event.data["service"]
        value = {"turn_on": "on", "turn_off": "off"}.get(service, data.get("option", data.get("value")))
        sent.append([f"{event.data['domain']}.{service}", entity_id, value])
        state = hass.states.get(entity_id)
        hass.states.async_set(entity_id, str(value), state.attributes if state else {})

    hass.bus.async_listen(EVENT_CALL_SERVICE, call)
    return sent


async def load(hass: HomeAssistant, setup: str) -> MockConfigEntry:
    """The entry as the release saved it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Sungrow Battery Optimizer",
        entry_id="existing",
        options=SETUPS[setup],
        version=1,
        minor_version=7,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def configure(hass: HomeAssistant, entry: MockConfigEntry) -> dict:
    """Go through Configure and save every page as it is shown."""
    pages = {}
    r = await hass.config_entries.options.async_init(entry.entry_id)
    while r["type"] == "form":
        fields, answer = {}, {}
        for key in r["data_schema"].schema:
            suggested = (key.description or {}).get("suggested_value")
            shown = key.default() if callable(key.default) else suggested
            fields[str(key)] = shown
            if shown is not None:
                answer[str(key)] = shown
        assert not r["errors"], r["errors"]
        pages[r["step_id"]] = fields
        r = await hass.config_entries.options.async_configure(r["flow_id"], answer)
    await hass.async_block_till_done()
    return pages


async def life(hass: HomeAssistant, setup: str, hass_storage: dict) -> dict:
    """What a setup goes through, and all that shows on the outside."""
    out: dict = {}
    sent = inverter(hass, setup)

    async def phase(name: str) -> None:
        await hass.async_block_till_done()
        out.setdefault("sent", {})[name] = list(sent)
        sent.clear()

    entry = await load(hass, setup)
    out["version"] = [entry.version, entry.minor_version]
    out["entities"] = sorted(
        [e.entity_id, e.unique_id] for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    )
    await phase("shadow mode")
    await hass.services.async_call(DOMAIN, "enable_control", {}, blocking=True)
    await phase("control on: charge")
    await hass.async_block_till_done(wait_background_tasks=True)
    out["state"] = json.loads(json.dumps(hass_storage[STATE]))
    hass.states.async_set("sensor.battery_level", "100", {"unit_of_measurement": "%"})
    await phase("target reached")
    hass.states.async_set("sensor.ev_power", "7000", {"unit_of_measurement": "W"})
    await phase("car charges")
    hass.states.async_set("sensor.ev_power", "0", {"unit_of_measurement": "W"})
    await phase("car done")
    set_states_sell = hass.states.get("sensor.sell").attributes["prices"]
    hass.states.async_set("sensor.sell", "-1", {"prices": [{**p, "price": -1} for p in set_states_sell]})
    await hass.services.async_call(DOMAIN, "plan_now", {}, blocking=True)
    await phase("export price below zero")
    await hass.services.async_call(DOMAIN, "disable_control", {}, blocking=True)
    await phase("control off")
    out["configure"] = await configure(hass, entry)
    out["options"] = dict(entry.options)
    return json.loads(json.dumps(out))


async def restart(hass: HomeAssistant, setup: str, state: dict, hass_storage: dict) -> dict:
    """The release was in the middle of a charge when Home Assistant restarted with the update."""
    # The inverter's integration has numbers, so their action is there before the charge goes on.
    assert await async_setup_component(hass, "number", {})
    sent = inverter(hass, setup)
    hass.states.async_set("number.battery_max_discharge_power", "10")
    hass_storage[STATE] = state
    entry = await load(hass, setup)
    out = {"after the restart": list(sent)}
    sent.clear()
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    out["removed"] = list(sent)
    return json.loads(json.dumps(out))


def recorded(setup: str, part: str, now: dict) -> dict:
    """What the release did. With RECORD_RELEASE set, it is written down instead."""
    every = json.loads(RELEASE.read_text()) if RELEASE.exists() else {}
    if RECORD:
        every.setdefault(setup, {})[part] = now
        RELEASE.write_text(json.dumps(every, indent=1) + "\n")
    return every[setup][part]


@pytest.mark.parametrize("setup", SETUPS)
async def test_an_existing_setup_stays_as_it_was(hass_tz, hass_storage, setup):  # noqa: F811
    now = await life(hass_tz, setup, hass_storage)
    assert now == recorded(setup, "life", now)
    assert now["options"] == SETUPS[setup], "saving Configure untouched changes nothing"


@pytest.mark.parametrize("setup", SETUPS)
async def test_a_running_charge_survives_the_update(hass_tz, hass_storage, setup):  # noqa: F811
    state = json.loads(RELEASE.read_text())[setup]["life"]["state"]
    now = await restart(hass_tz, setup, state, hass_storage)
    assert now == recorded(setup, "restart", now)


def test_saved_inverter_names_stay():
    """Setups hold these. One that is renamed or gone would turn into the generic adapter."""
    assert {"sungrow", "generic"} <= INVERTERS.keys()
    assert next(iter(INVERTERS)) == "sungrow", "the default"


def test_every_inverter_is_named_in_setup():
    texts = json.loads((COMPONENT / "strings.json").read_text())
    assert texts["selector"]["adapter"]["options"].keys() == INVERTERS.keys()


@pytest.mark.parametrize("engine", ["planner", "executor", "coordinator"])
def test_the_engine_knows_no_maker(engine):
    """What is particular to an inverter belongs in its adapter."""
    code = (COMPONENT / f"{engine}.py").read_text().lower()
    assert [maker for maker in INVERTERS if maker != "generic" and maker in code] == []

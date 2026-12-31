"""The diagnostics file and the debug log: enough to see what was sent and what became of it."""

from __future__ import annotations

import json
import logging

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.json import ExtendedJSONEncoder
import pytest

from custom_components.sungrow_battery_optimizer.const import DOMAIN
from custom_components.sungrow_battery_optimizer.diagnostics import async_get_config_entry_diagnostics
from custom_components.sungrow_battery_optimizer.inverters.generic import GenericAdapter

from .test_init import hass_tz  # noqa: F401
from .test_upgrade import SETUPS, inverter, load


@pytest.mark.parametrize("setup", SETUPS)
async def test_the_file_shows_settings_commands_and_plan(hass_tz, setup):  # noqa: F811
    hass = hass_tz
    inverter(hass, setup)
    entry = await load(hass, setup)
    await hass.services.async_call(DOMAIN, "enable_control", {}, blocking=True)
    await entry.runtime_data.async_execute()
    raw = await async_get_config_entry_diagnostics(hass, entry)
    found = json.loads(json.dumps(raw, cls=ExtendedJSONEncoder))
    assert found["options"] == SETUPS[setup]
    assert found["entities"]["sensor.battery_level"]["state"] == "30"
    assert "friendly_name" not in json.dumps(found["entities"])
    assert found["switches"]["control"] is True
    assert found["charge"]["power_w"] == found["charge_w"] == 2979
    assert found["limits_to_put_back"] == {"number.battery_max_discharge_power": 4500}
    sent = [e for e in found["sent"] if "action" in e]
    power = "number.battery_forced_charge_discharge_power"
    assert {"entity_id": power, "value": 2979} in [e["data"] for e in sent]
    assert all(e["error"] is None and e["time"] for e in sent)
    assert power in [e["entity_id"] for e in found["sent"] if "took" in e]
    assert found["plan"]
    assert ", 3.0 kW)" in entry.runtime_data.snapshot.summary[0], "the 2979 W that was sent"


async def test_the_file_of_an_entry_that_is_not_loaded(hass: HomeAssistant):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(domain=DOMAIN, options=SETUPS["generic"], version=1, minor_version=7)
    assert (await async_get_config_entry_diagnostics(hass, entry))["options"] == SETUPS["generic"]


async def test_refused_and_ignored_commands_are_kept(hass: HomeAssistant, caplog):
    async def refuse(call: ServiceCall) -> None:
        raise ValueError("out of range")

    hass.services.async_register("number", "set_value", refuse)
    hass.states.async_set("number.limit", "4500")
    adapter = GenericAdapter(hass, {"max_discharge_entity": "number.limit"})
    adapter.want(adapter.discharge_writes(10))
    with caplog.at_level(logging.DEBUG, logger=f"custom_components.{DOMAIN}"):
        for minute in range(17):
            await adapter.async_apply(minute * 60_000)
    first, last = adapter.events[0], adapter.events[-1]
    assert first["data"] == {"entity_id": "number.limit", "value": 10}
    assert first["error"] == "ValueError: out of range"
    assert last["gave_up_on"] == "10" and last["reads"] == "4500"
    assert "Calling number.set_value" in caplog.text
    assert "number.limit reads 4500, should be 10" in caplog.text

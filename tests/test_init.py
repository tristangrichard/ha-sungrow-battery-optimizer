"""The integration in Home Assistant: setup, shadow mode, control and the switches."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from homeassistant.const import EVENT_CALL_SERVICE, EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
    mock_restore_cache,
)

from custom_components.sungrow_battery_optimizer.adapters import SungrowAdapter, Write
from custom_components.sungrow_battery_optimizer.const import (
    CONF_ADAPTER,
    CONF_BUY_PRICE_ENTITIES,
    CONF_CAPACITY_KWH,
    CONF_EV_POWER_ENTITY,
    CONF_HOUSE_LOAD_ENTITY,
    CONF_LEVEL_ENTITY,
    CONF_LEVEL_SCALE,
    CONF_MAX_CHARGE_KW,
    CONF_MAX_DISCHARGE_KW,
    CONF_SELL_PRICE_ENTITIES,
    DOMAIN,
)

NOW = datetime(2026, 12, 10, 1, 0, tzinfo=dt_util.UTC)  # 02:00 in Copenhagen

NUMBER = "number.battery_house_load_percentile"
GENTLE_MIN = "number.battery_gentle_charging_minimum_power"


def _prices(start: datetime, fn, hours: int = 24) -> list[dict]:
    return [
        {
            "start": (start + timedelta(minutes=15 * i)).isoformat(),
            "end": (start + timedelta(minutes=15 * (i + 1))).isoformat(),
            "price": fn(i / 4),
        }
        for i in range(hours * 4)
    ]


@pytest.fixture
async def hass_tz(hass: HomeAssistant, freezer):
    """Copenhagen time, 02:00."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to(NOW)
    return hass


def set_states(hass: HomeAssistant, *, level: float = 30, ev_w: float = 0, sell: float = 0.5, buy=None):
    start = NOW.replace(minute=0)
    hass.states.async_set("sensor.price", "2.0", {"prices": _prices(start, buy or (lambda h: 1.0 if h < 3 else 4.0))})
    hass.states.async_set("sensor.sell", "0.5", {"prices": _prices(start, lambda h: sell)})
    hass.states.async_set("sensor.battery_level", str(level), {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.load_power", "800", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.ev_power", str(ev_w), {"unit_of_measurement": "W"})
    hass.states.async_set("select.ems_mode", "Self-consumption mode (default)")
    hass.states.async_set("select.battery_forced_charge_discharge", "Stop (default)")
    hass.states.async_set("number.battery_forced_charge_discharge_power", "0")
    hass.states.async_set("number.battery_max_discharge_power", "4500")
    hass.states.async_set("switch.export_power_limit", "off")
    hass.states.async_set("number.export_power_limit", "8000")


OPTIONS = {
    CONF_ADAPTER: "sungrow",
    CONF_BUY_PRICE_ENTITIES: ["sensor.price"],
    CONF_SELL_PRICE_ENTITIES: ["sensor.sell"],
    CONF_HOUSE_LOAD_ENTITY: "sensor.load_power",
    CONF_EV_POWER_ENTITY: "sensor.ev_power",
    CONF_LEVEL_ENTITY: "sensor.battery_level",
    CONF_LEVEL_SCALE: "usable",
    CONF_CAPACITY_KWH: 9.6,
    CONF_MAX_CHARGE_KW: 4.5,
    CONF_MAX_DISCHARGE_KW: 4.5,
}


@pytest.fixture
def calls(hass: HomeAssistant):
    """Record the inverter writes."""
    numbers: list[SimpleNamespace] = []

    @callback
    def number_call(event: Event) -> None:
        # The integration's own slider loads the real number.set_value, so that can't be a mock.
        data = event.data["service_data"]
        if (event.data["domain"], event.data["service"]) == ("number", "set_value") and data["entity_id"] != NUMBER:
            numbers.append(SimpleNamespace(data=data))

    hass.bus.async_listen(EVENT_CALL_SERVICE, number_call)
    return {
        "select": async_mock_service(hass, "select", "select_option"),
        "number": numbers,
        "on": async_mock_service(hass, "switch", "turn_on"),
        "off": async_mock_service(hass, "switch", "turn_off"),
    }


def writes(calls) -> list[tuple]:
    out = []
    for c in calls["select"]:
        out.append((c.data["entity_id"], c.data["option"]))
    for c in calls["number"]:
        out.append((c.data["entity_id"], c.data["value"]))
    for c in calls["on"]:
        out.append((c.data["entity_id"], "on"))
    for c in calls["off"]:
        out.append((c.data["entity_id"], "off"))
    return out


async def setup(hass: HomeAssistant, **options) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="Battery", data={}, options={**OPTIONS, **options})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_plans_in_shadow_mode_without_writing(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    await setup(hass)
    assert hass.states.get("switch.battery_control").state == "off"
    assert hass.states.get("switch.battery_enabled").state == "on"
    action = hass.states.get("sensor.battery_current_action")
    assert action.state == "charge", action.attributes
    nxt = hass.states.get("sensor.battery_next_charge_window")
    assert nxt.attributes["target_level"] > 30, "the first night window's target"
    assert nxt.attributes["windows"]
    plan = hass.states.get("sensor.battery_plan")
    assert plan.attributes["steps"]
    assert float(hass.states.get("sensor.battery_estimated_savings_vs_self_consumption").state) > 0
    assert hass.states.get("sensor.battery_decisions_today").attributes["past"][0]["action"] == "charge"
    assert writes(calls) == [], "shadow mode writes nothing"


async def test_control_starts_charge_and_hands_back(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    await setup(hass)
    await hass.services.async_call(DOMAIN, "enable_control", {}, blocking=True)
    await hass.async_block_till_done()
    w = writes(calls)
    assert ("select.ems_mode", "Forced mode") in w
    assert ("select.battery_forced_charge_discharge", "Forced charge") in w
    assert ("number.battery_max_discharge_power", 10) in w
    assert any(e == "number.battery_forced_charge_discharge_power" and v >= 1000 for e, v in w)
    for c in calls.values():
        c.clear()
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.battery_control"}, blocking=True)
    w = writes(calls)
    assert ("select.battery_forced_charge_discharge", "Stop (default)") in w
    assert ("select.ems_mode", "Self-consumption mode (default)") in w
    assert ("number.battery_max_discharge_power", 4500) in w


EMS_KEYS = {"options": ["self_consumption", "forced", "external_ems", "vpp"]}
CMD_KEYS = {"options": ["stop", "charge", "discharge"]}


def set_key_dropdowns(hass: HomeAssistant, ems: str = "self_consumption", cmd: str = "stop") -> None:
    """The dropdowns as the Sungrow Modbus integration has them."""
    hass.states.async_set("select.ems_mode", ems, EMS_KEYS)
    hass.states.async_set("select.battery_forced_charge_discharge", cmd, CMD_KEYS)


async def test_control_writes_the_integrations_option_keys(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    set_key_dropdowns(hass)
    await setup(hass)
    await hass.services.async_call(DOMAIN, "enable_control", {}, blocking=True)
    await hass.async_block_till_done()
    selects = [x for x in writes(calls) if x[0].startswith("select.")]
    assert ("select.ems_mode", "forced") in selects
    assert ("select.battery_forced_charge_discharge", "charge") in selects
    assert {v for _, v in selects} == {"forced", "charge"}
    set_key_dropdowns(hass, "forced", "charge")
    for c in calls.values():
        c.clear()
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.battery_control"}, blocking=True)
    selects = [x for x in writes(calls) if x[0].startswith("select.")]
    assert ("select.battery_forced_charge_discharge", "stop") in selects
    assert ("select.ems_mode", "self_consumption") in selects
    assert {v for _, v in selects} == {"stop", "self_consumption"}


async def test_confirmed_key_is_not_resent_after_the_dropdown_was_gone(hass, calls):
    adapter = SungrowAdapter(hass, {})
    adapter.want([Write("select.ems_mode", "Forced mode")])
    hass.states.async_set("select.ems_mode", "forced", EMS_KEYS)
    await adapter.async_apply(0)
    await adapter.async_apply(60_000)
    assert writes(calls) == [("select.ems_mode", "forced")]
    hass.states.async_remove("select.ems_mode")
    await adapter.async_apply(120_000)
    hass.states.async_set("select.ems_mode", "self_consumption", EMS_KEYS)
    await adapter.async_apply(180_000)
    assert writes(calls) == [("select.ems_mode", "forced")], "a manual change stays"


async def test_text_dropdown_still_gets_the_text(hass, calls):
    adapter = SungrowAdapter(hass, {})
    adapter.want([Write("select.ems_mode", "Forced mode")])
    hass.states.async_set("select.ems_mode", "x", {"options": ["Self-consumption mode (default)", "Forced mode"]})
    await adapter.async_apply(0)
    assert writes(calls) == [("select.ems_mode", "Forced mode")]


async def test_charge_stops_when_level_reaches_target(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    await setup(hass)
    await hass.services.async_call(DOMAIN, "enable_control", {}, blocking=True)
    for c in calls.values():
        c.clear()
    hass.states.async_set("sensor.battery_level", "100", {"unit_of_measurement": "%"})
    await hass.async_block_till_done()
    assert ("select.battery_forced_charge_discharge", "Stop (default)") in writes(calls)


async def test_charging_car_holds_the_battery(hass_tz, calls):
    hass = hass_tz
    set_states(hass, level=100, buy=lambda h: 4.0 if h < 6 else 1.0)
    await setup(hass)
    await hass.services.async_call(DOMAIN, "enable_control", {}, blocking=True)
    assert not any(e == "number.battery_max_discharge_power" for e, _ in writes(calls)), "nothing to limit"
    for c in calls.values():
        c.clear()
    hass.states.async_set("sensor.ev_power", "7000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert ("number.battery_max_discharge_power", 10) in writes(calls)
    assert hass.states.get("sensor.battery_discharge_limit").state == "10"


async def test_export_limited_at_low_export_price_whatever_the_battery(hass_tz, calls):
    hass = hass_tz
    set_states(hass, level=50, sell=-0.1, buy=lambda h: 4.0)
    await setup(hass)
    # The integration's own switches load the switch domain, whose services replace the mocks.
    calls["on"] = async_mock_service(hass, "switch", "turn_on")
    calls["off"] = async_mock_service(hass, "switch", "turn_off")
    assert hass.states.get("sensor.battery_current_action").attributes["export_limited"] is True
    await hass.services.async_call(DOMAIN, "enable_control", {}, blocking=True)
    w = writes(calls)
    assert ("number.export_power_limit", 0) in w and ("switch.export_power_limit", "on") in w
    for c in calls.values():
        c.clear()
    await hass.config_entries.async_entries(DOMAIN)[0].runtime_data.async_set_export_limiting(False)
    w = writes(calls)
    assert ("switch.export_power_limit", "off") in w and ("number.export_power_limit", 8000) in w


async def test_export_not_limited_above_threshold(hass_tz, calls):
    hass = hass_tz
    set_states(hass, sell=0.5)
    await setup(hass)
    calls["on"] = async_mock_service(hass, "switch", "turn_on")
    calls["off"] = async_mock_service(hass, "switch", "turn_off")
    await hass.services.async_call(DOMAIN, "enable_control", {}, blocking=True)
    assert hass.states.get("sensor.battery_current_action").attributes["export_limited"] is False
    w = writes(calls)
    assert not any(e.endswith("export_power_limit") for e, _ in w), "nothing to limit"


async def test_master_switch_stops_everything(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    await setup(hass)
    await hass.services.async_call(DOMAIN, "enable_control", {}, blocking=True)
    for c in calls.values():
        c.clear()
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.battery_enabled"}, blocking=True)
    w = writes(calls)
    assert ("select.battery_forced_charge_discharge", "Stop (default)") in w
    assert hass.states.get("sensor.battery_current_action").state == "unknown"
    for c in calls.values():
        c.clear()
    await hass.services.async_call(DOMAIN, "plan_now", {}, blocking=True)
    assert writes(calls) == []
    assert hass.states.get("sensor.battery_current_action").state == "unknown"


async def test_waits_for_inputs_after_a_restart(hass_tz, calls):
    hass = hass_tz
    await setup(hass)
    assert hass.states.get("sensor.battery_plan").state == "unknown"
    set_states(hass)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await entry.runtime_data._restart_check(dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get("sensor.battery_plan").state != "unknown"


async def test_charge_survives_a_reload(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    entry = await setup(hass)
    await hass.services.async_call(DOMAIN, "enable_control", {}, blocking=True)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.charge is not None
    assert hass.states.get("switch.battery_control").state == "on"


async def test_unload(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    entry = await setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_publishes_the_plan_sensors(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    await setup(hass)
    plan = hass.states.get("sensor.battery_grid_charge_plan")  # the entry is titled "Battery"
    assert int(plan.state) == len(plan.attributes["windows"]) > 0
    w = plan.attributes["windows"][0]
    assert set(w) == {"start", "end", "target_soc", "power_w"}
    assert w["start"].endswith("Z")
    assert plan.attributes["controller"] == "shadow"
    summary = hass.states.get("sensor.battery_plan_summary")
    assert summary.state.startswith("Charging to ")
    assert summary.state.endswith("(plan only: Control is off)")
    assert summary.attributes["lines"][0].startswith("Now–")
    assert {"lines", "past", "log", "controller", "planned_at"} <= set(summary.attributes)


async def test_grid_charging_switch_stops_a_running_charge(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    entry = await setup(hass)
    await entry.runtime_data.async_set_control(True)
    await hass.async_block_till_done()
    assert ("select.battery_forced_charge_discharge", "Forced charge") in writes(calls)
    assert hass.states.get("sensor.battery_grid_charge_plan").attributes["controller"] == "optimizer"
    await entry.runtime_data.async_set_grid_charging(False)
    await hass.async_block_till_done()
    assert hass.states.get("switch.battery_grid_charging").state == "off"
    assert ("select.battery_forced_charge_discharge", "Stop (default)") in writes(calls)


async def test_gentle_charging_is_off_until_turned_on_and_remembered(hass_tz, calls):
    hass = hass_tz
    set_states(hass, level=10, buy=lambda h: 1.0 + 0.005 * h if h < 5 else 4.0)
    entry = await setup(hass)
    await entry.runtime_data.async_set_control(True)
    await hass.async_block_till_done()
    assert hass.states.get("switch.battery_gentle_charging").state == "off"
    power = "number.battery_forced_charge_discharge_power"
    fast = [v for e, v in writes(calls) if e == power][-1]

    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.battery_gentle_charging"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("switch.battery_gentle_charging").state == "on"
    planned = entry.runtime_data.snapshot.plan.charges[0].power_w
    assert planned < 3000 < 4000 < fast
    assert [v for e, v in writes(calls) if e == power][-1] == planned, "the running charge slows down at once"

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("switch.battery_gentle_charging").state == "on"
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.battery_gentle_charging"}, blocking=True)
    assert entry.runtime_data.settings.gentle_charging is False


async def test_gentle_minimum_power_slider(hass_tz, calls):
    hass = hass_tz
    set_states(hass, level=10, buy=lambda h: 1.0 + 0.005 * h if h < 5 else 4.0)
    entry = await setup(hass)
    coordinator = entry.runtime_data
    await coordinator.async_set_control(True)
    slider = hass.states.get(GENTLE_MIN)
    assert float(slider.state) == 1500, "a third of the maximum"
    assert (slider.attributes["min"], slider.attributes["max"], slider.attributes["step"]) == (1000, 4500, 100)

    def sent() -> list[tuple]:
        return [w for w in writes(calls) if w[0] != GENTLE_MIN]

    before, earlier = coordinator.snapshot.plan, sent()
    await set_number(hass, GENTLE_MIN, 2000)
    assert float(hass.states.get(GENTLE_MIN).state) == 2000
    assert coordinator.snapshot.plan is before, "gentle charging is off: nothing to plan again"
    assert sent() == earlier

    power = "number.battery_forced_charge_discharge_power"
    await coordinator.async_set_gentle_charging(True)
    await hass.async_block_till_done()
    slow = [v for e, v in writes(calls) if e == power][-1]
    assert 2000 <= slow < 3500
    await set_number(hass, GENTLE_MIN, 3500)
    assert [v for e, v in writes(calls) if e == power][-1] >= 3500, "the running charge speeds up at once"

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert float(hass.states.get(GENTLE_MIN).state) == 3500, "kept over a restart"
    assert entry.runtime_data.settings.gentle_power_w == 3500


async def test_upgrade_drops_the_full_by_morning_rule(hass_tz, calls):
    set_states(hass_tz)
    old = {"full_charge_peak_ratio": 2.0, "night_end_hour": 6}
    entry = MockConfigEntry(
        domain=DOMAIN, title="Battery", options={**OPTIONS, **old, "load_percentile": 70}, version=1, minor_version=3
    )
    entry.add_to_hass(hass_tz)
    assert await hass_tz.config_entries.async_setup(entry.entry_id)
    assert entry.minor_version == 7
    assert not old.keys() & entry.options.keys()
    assert entry.options["load_percentile"] == 70


async def test_upgrade_drops_the_links_to_helpers_and_keeps_control(hass_tz, calls, hass_storage):
    hass = hass_tz
    set_states(hass)
    hass.states.async_set("input_select.battery_mode", "Manual")
    hass.states.async_set("input_boolean.battery_grid_charging", "off")
    helpers = {
        "next_charge_start_helper": "input_datetime.battery_charge_start",
        "next_charge_end_helper": "input_datetime.battery_charge_end",
        "target_level_helper": "input_number.battery_charge_target",
        "grid_charging_entity": "input_boolean.battery_grid_charging",
        "control_entity": "input_select.battery_mode",
        "control_on_option": "Optimizer",
        "control_off_option": "Manual",
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Battery",
        options={**OPTIONS, **helpers, "load_percentile": 90},
        version=1,
        minor_version=2,
    )
    entry.add_to_hass(hass)
    key = f"{DOMAIN}.{entry.entry_id}.state"
    hass_storage[key] = {"version": 1, "key": key, "data": {"control_enabled": True, "grid_charging_allowed": True}}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.minor_version == 7
    assert not helpers.keys() & entry.options.keys()
    assert entry.options["load_percentile"] == 90, "only the first upgrade moves the old default"
    assert hass.states.get("switch.battery_control").state == "on", "as saved, whatever the helpers say"
    assert hass.states.get("switch.battery_grid_charging").state == "on"


def set_power(hass: HomeAssistant, watts: float, level: float, unit: str = "W") -> None:
    hass.states.async_set("sensor.battery_power", str(watts), {"unit_of_measurement": unit})
    hass.states.async_set("sensor.battery_level", str(level), {"unit_of_measurement": "%"})


async def run_minutes(hass: HomeAssistant, freezer, minutes: int) -> None:
    for _ in range(minutes):
        freezer.tick(timedelta(minutes=1))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()


async def test_savings_sensors_need_a_power_sensor(hass_tz, calls):
    set_states(hass_tz)
    await setup(hass_tz)
    assert hass_tz.states.get("sensor.battery_total_saved") is None


@pytest.mark.parametrize("sign", ["discharging", "charging"])
async def test_counts_savings_in_shadow_mode_and_after_a_reload(hass_tz, calls, freezer, sign):
    hass = hass_tz
    flip = 1 if sign == "discharging" else -1
    set_states(hass, level=0, buy=lambda h: 1.0 if h < 0.5 else 4.0)
    set_power(hass, 0, 0)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Battery",
        data={},
        options={**OPTIONS, "battery_power_entity": "sensor.battery_power", "battery_power_sign": sign},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await run_minutes(hass, freezer, 1)
    set_power(hass, -4000 * flip, 8)
    await run_minutes(hass, freezer, 20)
    assert float(hass.states.get("sensor.battery_total_saved").state) == 0
    set_power(hass, 0, 8)
    await run_minutes(hass, freezer, 12)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    # With the planner off it still counts: the battery works by itself.
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.battery_enabled"}, blocking=True)
    set_power(hass, 800 * flip, 8)
    await run_minutes(hass, freezer, 30)
    total = hass.states.get("sensor.battery_total_saved")
    assert float(total.state) > 0.5
    assert total.attributes["state_class"] == "total"
    assert total.attributes["average_price_avoided"] == 4.0
    assert total.attributes["delivered_kwh"] == pytest.approx(0.38, abs=0.02)
    today = hass.states.get("sensor.battery_saved_today")
    assert today.state == total.state
    month = hass.states.get("sensor.battery_saved_this_month")
    year = hass.states.get("sensor.battery_saved_this_year")
    assert month.state == year.state == total.state
    assert month.attributes["last_reset"] == "2026-12-01T00:00:00+01:00"
    assert year.attributes["last_reset"] == "2026-01-01T00:00:00+01:00"
    assert today.attributes["last_reset"] == "2026-12-10T00:00:00+01:00"
    assert writes(calls) == []
    draw = entry.runtime_data.inverter_draw
    assert draw.samples >= 30
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.inverter_draw == draw, "kept over a reload"


async def test_reload_after_startup_logs_no_error(hass_tz, calls, caplog):
    hass = hass_tz
    set_states(hass)
    hass.set_state(CoreState.starting)
    entry = await setup(hass)
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.battery_plan").state != "unknown", "plans once Home Assistant has started"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert "Unable to remove unknown job listener" not in caplog.text


async def test_unload_before_startup_finishes(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    hass.set_state(CoreState.starting)
    entry = await setup(hass)
    coordinator = entry.runtime_data
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert coordinator.snapshot.plan is None, "the listener is gone"


async def test_plan_sensors_are_named_after_the_entry(hass_tz, calls):
    """No fixed entity IDs: an existing sensor of the same name does not push ours to _2."""
    hass = hass_tz
    set_states(hass)
    hass.states.async_set("sensor.battery_grid_charge_plan", "7", {"windows": []})
    entry = MockConfigEntry(domain=DOMAIN, title="Home battery", data={}, options=OPTIONS)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_battery_grid_charge_plan").attributes["windows"]
    assert hass.states.get("sensor.home_battery_plan_summary").attributes["lines"]
    assert hass.states.get("sensor.battery_grid_charge_plan").state == "7", "someone else's sensor is left alone"
    assert hass.states.get("sensor.home_battery_grid_charge_plan_2") is None


async def test_plan_summary_keeps_todays_log_across_a_restart(hass_tz, calls):
    """The log of earlier today comes from the sensor's own saved state, not from another entity."""
    hass = hass_tz
    set_states(hass)
    start = int(dt_util.start_of_local_day().timestamp() * 1000) + 60 * 60 * 1000
    saved = {
        "start": start,
        "end": start + 30 * 60 * 1000,
        "key": "Hold the battery at",
        "text": "Hold",
        "fromPct": 40,
        "toPct": 40,
    }
    mock_restore_cache(hass, [State("sensor.battery_plan_summary", "x", {"log": [saved]})])
    hass.states.async_set("sensor.other_plan_summary", "x", {"log": [{**saved, "fromPct": 99}]})
    await setup(hass)
    hass.config_entries.async_entries(DOMAIN)[0].runtime_data._publish_plan_sensors(
        int(dt_util.utcnow().timestamp() * 1000), 50
    )
    log = hass.states.get("sensor.battery_plan_summary")
    coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    assert coordinator.describer.log[0]["start"] == start
    assert coordinator.describer.log[0]["fromPct"] == 40
    assert log is not None


async def test_renames_the_old_fixed_plan_sensor_ids(hass_tz, calls):
    """0.2.x registered sensor.battery_grid_charge_plan(_2) and sensor.battery_plan_summary(_2)."""
    hass = hass_tz
    set_states(hass)
    entry = MockConfigEntry(domain=DOMAIN, title="Battery optimizer", data={}, options=OPTIONS)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_grid_charge_plan", suggested_object_id="battery_grid_charge_plan_2"
    )
    registry.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_plan_summary", suggested_object_id="battery_plan_summary"
    )
    registry.async_get_or_create("sensor", DOMAIN, f"{entry.entry_id}_plan", suggested_object_id="my_own_plan_name")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.battery_optimizer_grid_charge_plan").attributes["windows"]
    assert hass.states.get("sensor.battery_optimizer_plan_summary").attributes["lines"]
    assert hass.states.get("sensor.battery_grid_charge_plan_2") is None
    assert hass.states.get("sensor.battery_plan_summary") is None
    assert hass.states.get("sensor.my_own_plan_name") is not None, "IDs the user chose are left alone"


async def test_removes_the_old_target_level_sensor(hass_tz, calls):
    """Before 0.19.0 there was a target level sensor. It goes, also when the user renamed it."""
    hass = hass_tz
    set_states(hass)
    entry = MockConfigEntry(domain=DOMAIN, title="Battery", data={}, options=OPTIONS)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_target_level", suggested_object_id="my_target", config_entry=entry
    )
    other = registry.async_get_or_create("sensor", "other", "target_level", suggested_object_id="battery_target_level")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(old.entity_id) is None
    assert hass.states.get(old.entity_id) is None
    assert registry.async_get(other.entity_id) is not None, "another integration's sensor is left alone"


@pytest.mark.parametrize(("before", "after"), [(90, 60), (75, 75)])
async def test_old_default_load_percentile_is_moved(hass_tz, calls, before, after):
    set_states(hass_tz)
    entry = MockConfigEntry(
        domain=DOMAIN, title="Battery", options={**OPTIONS, "load_percentile": before}, version=1, minor_version=1
    )
    entry.add_to_hass(hass_tz)
    assert await hass_tz.config_entries.async_setup(entry.entry_id)
    assert entry.options["load_percentile"] == after
    assert entry.minor_version == 7


async def set_number(hass: HomeAssistant, entity_id: str, value: float) -> None:
    await hass.services.async_call("number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True)
    await hass.async_block_till_done()


async def set_percentile(hass: HomeAssistant, value: float) -> None:
    await set_number(hass, NUMBER, value)


async def test_load_percentile_slider_plans_without_a_reload(hass_tz, calls, freezer):
    hass = hass_tz
    set_states(hass)
    entry = await setup(hass)
    coordinator = entry.runtime_data
    assert float(hass.states.get(NUMBER).state) == 60
    before = coordinator.snapshot.plan
    await set_percentile(hass, 90)
    assert float(hass.states.get(NUMBER).state) == 90
    assert entry.options["load_percentile"] == 90, "the options page shows it too"
    assert entry.runtime_data is coordinator, "no reload"
    assert coordinator.snapshot.plan is not before, "planned again"
    assert writes(calls) == []
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert float(hass.states.get(NUMBER).state) == 90, "kept over a restart"


async def test_load_percentile_reaches_the_forecast(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    entry = await setup(hass)
    now = int(dt_util.utcnow().timestamp() * 1000)
    quarter = 15 * 60 * 1000
    first = now // quarter * quarter - 10 * 96 * quarter
    entry.runtime_data.history = [
        {"t": first + i * quarter, "house_kwh": 0.1 * (1 + i // 96 % 5 / 10)} for i in range(10 * 96)
    ]

    def planned() -> float:
        return sum(q.load_kwh for q in entry.runtime_data.snapshot.plan.quarters[1:])

    await set_percentile(hass, 50)
    typical = planned()
    await set_percentile(hass, 100)
    assert planned() > typical * 1.1


async def test_options_still_reload_and_reach_the_slider(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    entry = await setup(hass)
    coordinator = entry.runtime_data
    hass.config_entries.async_update_entry(entry, options={**entry.options, "load_percentile": 37})
    await hass.async_block_till_done()
    assert entry.runtime_data is not coordinator
    assert float(hass.states.get(NUMBER).state) == 37, "a value the slider can't be set to is kept"


async def test_load_percentile_can_be_set_while_switched_off(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    entry = await setup(hass)
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.battery_enabled"}, blocking=True)
    await set_percentile(hass, 80)
    assert float(hass.states.get(NUMBER).state) == 80
    assert entry.options["load_percentile"] == 80


WINDOWS = {
    "no_discharge_from": "12:00:00",
    "no_discharge_to": "14:00:00",
    "discharge_window_entities": ["sensor.weekday_1", "sensor.weekday_2"],
    "weekend_discharge_window_entities": ["sensor.weekend_1"],
    "weekend_schedule_entity": "binary_sensor.weekend",
}


def set_windows(hass: HomeAssistant, first="16:00-24:00", second="00:00-10:00", weekend="00:00-24:00", flag="on"):
    hass.states.async_set("sensor.weekday_1", first)
    hass.states.async_set("sensor.weekday_2", second)
    hass.states.async_set("sensor.weekend_1", weekend)
    hass.states.async_set("binary_sensor.weekend", flag)


def blocked_hours(entry) -> set[int]:
    """The local hours of the plan in which the inverter won't discharge."""
    quarters = entry.runtime_data.snapshot.plan.quarters
    return {dt_util.as_local(dt_util.utc_from_timestamp(q.start / 1000)).hour for q in quarters if q.no_discharge}


async def test_plan_follows_the_inverters_discharge_windows(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    set_windows(hass)
    entry = await setup(hass, **WINDOWS)
    assert blocked_hours(entry) == set(range(10, 16)), "the inverter's windows, not the typed 12:00-14:00"
    assert hass.states.get("sensor.battery_plan").attributes["no_discharge_source"] == "inverter"
    before = entry.runtime_data.snapshot.plan

    hass.states.async_set("sensor.weekday_1", "18:00-24:00")
    await hass.async_block_till_done()
    assert blocked_hours(entry) == set(range(10, 18)), "planned again at once"
    changed = entry.runtime_data.snapshot.plan
    assert changed is not before

    set_windows(hass, "unavailable", "unavailable", "unavailable", "unavailable")
    await hass.async_block_till_done()
    assert entry.runtime_data.snapshot.plan is changed, "no new plan for sensors that dropped out"
    await entry.runtime_data.async_plan("test")
    assert blocked_hours(entry) == set(range(10, 18)), "the last known windows stay"
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert blocked_hours(entry) == set(range(10, 18)), "over a restart too"


async def test_typed_window_until_the_inverters_have_been_read(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    set_windows(hass, second="unknown")
    entry = await setup(hass, **WINDOWS)
    assert blocked_hours(entry) == {12, 13}
    assert hass.states.get("sensor.battery_plan").attributes["no_discharge_source"] == "options"
    set_windows(hass)
    await hass.async_block_till_done()
    assert blocked_hours(entry) == set(range(10, 16))


async def test_weekend_windows_follow_the_weekend_switch(hass_tz, calls, freezer):
    hass = hass_tz
    set_states(hass)
    set_windows(hass)
    entry = await setup(hass, **WINDOWS)
    schedule = entry.runtime_data.discharge_schedule
    saturday = int(datetime(2026, 12, 12, 12, 0, tzinfo=dt_util.UTC).timestamp() * 1000)
    tz = dt_util.get_default_time_zone()
    assert not schedule.blocks(saturday, tz)
    hass.states.async_set("binary_sensor.weekend", "off")
    await hass.async_block_till_done()
    assert entry.runtime_data.discharge_schedule.blocks(saturday, tz), "off: the weekday windows count"


async def test_discharge_windows_are_saved_when_first_read(hass_tz, calls, hass_storage):
    hass = hass_tz
    set_states(hass)
    set_windows(hass)
    entry = await setup(hass)
    key = f"{DOMAIN}.{entry.entry_id}.state"
    assert hass_storage[key]["data"]["discharge_schedule"] is None
    # Chosen later: nothing else about the planner changes, so nothing else saves its state.
    hass.config_entries.async_update_entry(entry, options={**entry.options, **WINDOWS})
    await hass.async_block_till_done()
    assert entry.runtime_data.discharge_schedule is not None
    saved = hass_storage[key]["data"]["discharge_schedule"]
    assert saved == {"weekday": [[960, 1440], [0, 600]], "weekend": [[0, 1440]]}


@pytest.mark.parametrize(("before", "after"), [(0.1, None), (0.25, 0.25), (0, 0)])
async def test_old_default_wear_cost_becomes_automatic(hass_tz, calls, before, after):
    set_states(hass_tz)
    entry = MockConfigEntry(
        domain=DOMAIN, title="Battery", options={**OPTIONS, "wear_cost_per_kwh": before}, version=1, minor_version=5
    )
    entry.add_to_hass(hass_tz)
    assert await hass_tz.config_entries.async_setup(entry.entry_id)
    await hass_tz.async_block_till_done()
    assert entry.minor_version == 7
    assert entry.options.get("wear_cost_per_kwh") == after
    coordinator = entry.runtime_data
    prices = coordinator.buy_prices().values()
    expected = 0.05 * sum(prices) / len(prices) if after is None else after
    assert coordinator.wear_cost_per_kwh() == pytest.approx(expected), "what the savings count"
    assert coordinator.snapshot.plan.wear_cost_per_kwh == pytest.approx(expected), "what the plan uses"


MAX_SOC = "number.battery_max_soc"
SUMMER = "switch.battery_summer_limit"
JULY = datetime(2027, 7, 10, 10, 0, tzinfo=dt_util.UTC)


async def summer(hass: HomeAssistant, freezer, monkeypatch, *, held: float = 100, **options) -> MockConfigEntry:
    """July, in control, with the switch on."""
    freezer.move_to(JULY)
    monkeypatch.setattr("tests.test_init.NOW", JULY)
    set_states(hass, level=50)
    hass.states.async_set(MAX_SOC, str(held), {"unit_of_measurement": "%"})
    entry = await setup(hass, max_soc_entity=MAX_SOC, **options)
    await entry.runtime_data.async_set_control(True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": SUMMER}, blocking=True)
    await hass.async_block_till_done()
    return entry


async def test_summer_limit_writes_the_level_and_puts_it_back(hass_tz, calls, freezer, monkeypatch):
    hass = hass_tz
    entry = await summer(hass, freezer, monkeypatch)
    assert [v for e, v in writes(calls) if e == MAX_SOC] == [80]
    assert hass.states.get(SUMMER).attributes["max_level"] == 80
    assert entry.runtime_data.originals[MAX_SOC] == 100
    hass.states.async_set(MAX_SOC, "80")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(SUMMER).state == "on"
    await hass.services.async_call("switch", "turn_off", {"entity_id": SUMMER}, blocking=True)
    await hass.async_block_till_done()
    assert [v for e, v in writes(calls) if e == MAX_SOC][-1] == 100


async def test_summer_limit_writes_nothing_in_shadow_mode_and_hands_back(hass_tz, calls, freezer, monkeypatch):
    entry = await summer(hass_tz, freezer, monkeypatch)
    hass_tz.states.async_set(MAX_SOC, "80")
    await entry.runtime_data.async_set_control(False)
    assert [v for e, v in writes(calls) if e == MAX_SOC][-1] == 100
    calls["number"].clear()
    hass_tz.states.async_set(MAX_SOC, "100")
    await entry.runtime_data.async_plan()
    await run_minutes(hass_tz, freezer, 2)
    assert [v for e, v in writes(calls) if e == MAX_SOC] == []
    assert entry.runtime_data.snapshot.plan.quarters[0].max_soc_kwh == pytest.approx(7.68), "the plan shows it"


async def test_a_small_step_of_the_level_counts_as_a_change(hass_tz, calls, freezer, monkeypatch):
    entry = await summer(hass_tz, freezer, monkeypatch, held=85)
    calls["number"].clear()
    await run_minutes(hass_tz, freezer, 2)
    assert (MAX_SOC, 80) in writes(calls), "still 85, so it is sent again"
    assert not entry.runtime_data.adapter.settled(MAX_SOC)


async def test_an_own_lower_maximum_is_never_raised(hass_tz, calls, freezer, monkeypatch):
    entry = await summer(hass_tz, freezer, monkeypatch, held=70)
    assert [v for e, v in writes(calls) if e == MAX_SOC] == []
    assert hass_tz.states.get(SUMMER).attributes["max_level"] == 70
    assert entry.runtime_data.snapshot.plan.quarters[0].max_soc_kwh == pytest.approx(6.72)


@pytest.mark.parametrize(("scale", "level"), [("usable", 100), ("absolute", 80)])
async def test_both_battery_level_sensors_mean_the_same(hass_tz, calls, freezer, monkeypatch, scale, level):
    """At the 80% limit battery_level shows 100 and battery_level_nominal 80."""
    entry = await summer(hass_tz, freezer, monkeypatch, battery_level_scale=scale)
    hass_tz.states.async_set(MAX_SOC, "80")
    hass_tz.states.async_set("sensor.battery_level", str(level), {"unit_of_measurement": "%"})
    c = entry.runtime_data
    assert c.stored_kwh() == pytest.approx(7.68)
    assert c.usable_level() == pytest.approx(70 / 90 * 100)


async def test_lifts_the_limit_to_balance_the_cells(hass_tz, calls, freezer, monkeypatch):
    hass = hass_tz
    entry = await summer(hass, freezer, monkeypatch)
    c = entry.runtime_data
    hass.states.async_set(MAX_SOC, "80")
    await run_minutes(hass, freezer, 2)
    c.summer.since -= timedelta(days=12)
    await run_minutes(hass, freezer, 1)
    assert [v for e, v in writes(calls) if e == MAX_SOC][-1] == 100
    assert hass.states.get(SUMMER).attributes["balancing"] is True
    hass.states.async_set(MAX_SOC, "100")
    hass.states.async_set("sensor.battery_level", "100", {"unit_of_measurement": "%"})
    await run_minutes(hass, freezer, 61)
    assert hass.states.get(SUMMER).attributes["last_full"] == "2027-07-10"
    freezer.tick(timedelta(days=1))
    calls["number"].clear()
    await run_minutes(hass, freezer, 1)
    assert (MAX_SOC, 80) in writes(calls)


async def test_no_summer_limit_without_the_inverters_number(hass_tz, calls):
    set_states(hass_tz)
    await setup(hass_tz)
    assert hass_tz.states.get(SUMMER) is None


async def test_upgrade_fills_in_the_highest_battery_level(hass_tz, calls):
    set_states(hass_tz)
    hass_tz.states.async_set(MAX_SOC, "100", {"unit_of_measurement": "%"})
    entry = MockConfigEntry(domain=DOMAIN, title="Battery", options=OPTIONS, version=1, minor_version=6)
    entry.add_to_hass(hass_tz)
    assert await hass_tz.config_entries.async_setup(entry.entry_id)
    await hass_tz.async_block_till_done()
    assert entry.options["max_soc_entity"] == MAX_SOC
    assert hass_tz.states.get(SUMMER).state == "off"

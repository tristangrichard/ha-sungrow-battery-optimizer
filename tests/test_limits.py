"""The inverter's own limits come back as they were, the main fuse holds, and removal cleans up."""

# The fixtures come from test_init.
# ruff: noqa: F401, F811

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.sungrow_battery_optimizer.const import DOMAIN

from .test_init import OPTIONS, calls, hass_tz, run_minutes, set_states, setup, writes

DISCHARGE = "number.battery_max_discharge_power"
EXPORT = "number.export_power_limit"
EXPORT_SWITCH = "switch.export_power_limit"
POWER = "number.battery_forced_charge_discharge_power"
CMD = "select.battery_forced_charge_discharge"
LIMITS = (DISCHARGE, EXPORT, EXPORT_SWITCH)


def expensive(h: float) -> float:
    """The battery runs the house now: the grid is cheaper later."""
    return 4.0 if h < 6 else 1.0


def one_cheap_hour(h: float) -> float:
    """The battery charges now, at full power."""
    return 1.0 if h < 1 else 4.0


async def controlled(hass: HomeAssistant, calls, **options) -> MockConfigEntry:
    """Set up and turn Control on."""
    entry = await setup(hass, **options)
    # The integration's own switches load the switch domain, whose services replace the mocks.
    calls["on"] = async_mock_service(hass, "switch", "turn_on")
    calls["off"] = async_mock_service(hass, "switch", "turn_off")
    await entry.runtime_data.async_set_control(True)
    await hass.async_block_till_done()
    return entry


def clear(calls) -> None:
    for c in calls.values():
        c.clear()


def limit_writes(calls) -> list[tuple]:
    return [w for w in writes(calls) if w[0] in LIMITS]


def show(hass: HomeAssistant, calls) -> None:
    """The inverter takes over what was written."""
    for entity_id, value in writes(calls):
        state = hass.states.get(entity_id)
        hass.states.async_set(entity_id, str(value), state.attributes if state else None)


# ---- the inverter's own limits ------------------------------------------------------------


async def test_nothing_to_limit_writes_no_limits(hass_tz, calls, freezer):
    hass = hass_tz
    set_states(hass, level=100, buy=expensive)
    hass.states.async_set(EXPORT, "5000")
    hass.states.async_set(EXPORT_SWITCH, "on")
    hass.states.async_set(DISCHARGE, "6000")
    entry = await controlled(hass, calls)
    await run_minutes(hass, freezer, 3)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await run_minutes(hass, freezer, 3)
    assert limit_writes(calls) == []


async def test_nothing_to_limit_without_a_sell_price(hass_tz, calls, freezer):
    set_states(hass_tz, level=100, buy=expensive)
    await controlled(hass_tz, calls, sell_price_entities=[])
    await run_minutes(hass_tz, freezer, 3)
    assert limit_writes(calls) == []


@pytest.mark.parametrize("reload", [False, True])
async def test_export_limit_goes_back_to_what_it_was(hass_tz, calls, freezer, reload):
    hass = hass_tz
    set_states(hass, level=50, sell=-0.1, buy=expensive)
    hass.states.async_set(EXPORT, "5000")
    hass.states.async_set(EXPORT_SWITCH, "on")
    entry = await controlled(hass, calls)
    assert (EXPORT, 0) in writes(calls)
    show(hass, calls)
    await run_minutes(hass, freezer, 2)
    if reload:
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    clear(calls)
    await entry.runtime_data.async_set_export_limiting(False)
    assert (EXPORT, 5000) in writes(calls)
    assert (EXPORT_SWITCH, "off") not in writes(calls), "it was on"
    show(hass, calls)
    await run_minutes(hass, freezer, 2)
    # Lifted and arrived: a later change by the user is the new value to go back to.
    clear(calls)
    hass.states.async_set(EXPORT, "3000")
    await run_minutes(hass, freezer, 2)
    assert limit_writes(calls) == []
    await entry.runtime_data.async_set_export_limiting(True)
    show(hass, calls)
    await run_minutes(hass, freezer, 2)
    clear(calls)
    await entry.runtime_data.async_set_control(False)
    assert (EXPORT, 3000) in writes(calls)


async def test_discharge_limit_goes_back_to_what_it_was(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    hass.states.async_set(DISCHARGE, "6200")
    entry = await controlled(hass, calls)
    assert (DISCHARGE, 10) in writes(calls)
    show(hass, calls)
    clear(calls)
    await entry.runtime_data.async_set_control(False)
    assert (DISCHARGE, 6200) in writes(calls)


@pytest.mark.parametrize("state", ["unavailable", "unknown", None])
async def test_unreadable_limits_are_left_alone_until_they_are_back(hass_tz, calls, freezer, state):
    hass = hass_tz
    set_states(hass, sell=-0.1)
    for e in LIMITS:
        if state is None:
            hass.states.async_remove(e)
        else:
            hass.states.async_set(e, state)
    entry = await controlled(hass, calls)
    await run_minutes(hass, freezer, 2)
    assert limit_writes(calls) == []
    hass.states.async_set(DISCHARGE, "6200")
    hass.states.async_set(EXPORT, "5000")
    hass.states.async_set(EXPORT_SWITCH, "off")
    await run_minutes(hass, freezer, 1)
    assert set(limit_writes(calls)) == {(DISCHARGE, 10), (EXPORT, 0), (EXPORT_SWITCH, "on")}
    show(hass, calls)
    clear(calls)
    await entry.runtime_data.async_set_control(False)
    assert set(limit_writes(calls)) == {(DISCHARGE, 6200), (EXPORT, 5000), (EXPORT_SWITCH, "off")}


async def test_a_lost_hand_back_is_sent_again(hass_tz, calls, freezer):
    hass = hass_tz
    set_states(hass)
    entry = await controlled(hass, calls)
    show(hass, calls)
    await entry.runtime_data.async_set_control(False)
    clear(calls)
    await run_minutes(hass, freezer, 1)  # the inverter still shows 10 W and a forced charge
    assert (DISCHARGE, 4500) in writes(calls)
    assert (CMD, "Stop (default)") in writes(calls)
    show(hass, calls)
    await run_minutes(hass, freezer, 1)
    clear(calls)
    hass.states.async_set(DISCHARGE, "2000")
    await run_minutes(hass, freezer, 3)
    assert writes(calls) == [], "once it has arrived, the inverter is the user's"


async def test_a_lower_limit_of_the_users_is_never_raised(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    hass.states.async_set(DISCHARGE, "0")
    await controlled(hass, calls)
    assert not [w for w in writes(calls) if w[0] == DISCHARGE]


@pytest.mark.parametrize("limited", [False, True])
async def test_upgrade_in_control_lifts_the_limits_the_old_version_set(hass_tz, calls, hass_storage, freezer, limited):
    hass = hass_tz
    set_states(hass, level=100, buy=expensive, sell=0.5)
    hass.states.async_set(DISCHARGE, "10")  # the old version held the battery
    if limited:
        hass.states.async_set(EXPORT, "0")
        hass.states.async_set(EXPORT_SWITCH, "on")
    entry = MockConfigEntry(
        domain=DOMAIN, title="Battery", options={**OPTIONS, "export_normal_w": 7000}, version=1, minor_version=4
    )
    entry.add_to_hass(hass)
    key = f"{DOMAIN}.{entry.entry_id}.state"
    hass_storage[key] = {"version": 1, "key": key, "data": {"control_enabled": True, "export_limited": limited}}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await run_minutes(hass, freezer, 1)  # number.set_value isn't there for the first write
    assert "export_normal_w" not in entry.options
    w = limit_writes(calls)
    assert (DISCHARGE, 4500) in w
    assert ((EXPORT, 7000) in w) is limited
    assert not limited or entry.runtime_data.originals[EXPORT_SWITCH] == "off"


# ---- the main fuse ------------------------------------------------------------------------


def powers(calls) -> list[int]:
    return [v for e, v in writes(calls) if e == POWER]


async def ev(hass: HomeAssistant, watts: float) -> None:
    """The car charges; the house load includes it, and shows it a moment later."""
    hass.states.async_set("sensor.ev_power", str(watts), {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    hass.states.async_set("sensor.load_power", str(800 + watts), {"unit_of_measurement": "W"})


async def test_fuse_caps_the_power_that_is_sent(hass_tz, calls):
    set_states(hass_tz, buy=one_cheap_hour)
    await controlled(hass_tz, calls, main_fuse_kw=4)
    assert powers(calls)[-1] == 3200, "4 kW less 800 W for the house"


async def test_a_running_charge_makes_room_for_the_car(hass_tz, calls, freezer):
    hass = hass_tz
    set_states(hass, buy=one_cheap_hour)
    await controlled(hass, calls, main_fuse_kw=11)
    assert powers(calls)[-1] > 4000
    await ev(hass, 7000)
    await hass.async_block_till_done()
    assert powers(calls)[-1] == 3200
    await ev(hass, 9500)  # 700 W left: less than the lowest charge power
    await hass.async_block_till_done()
    assert (CMD, "Stop (default)") in writes(calls)
    assert powers(calls)[-1] == 0
    clear(calls)
    await ev(hass, 0)
    await hass.async_block_till_done()
    assert (CMD, "Forced charge") not in writes(calls), "not back up at once"
    await run_minutes(hass, freezer, 6)
    assert (CMD, "Forced charge") in writes(calls)
    assert powers(calls)[-1] > 4000


async def test_missing_readings_count_as_last_seen(hass_tz, calls, freezer):
    hass = hass_tz
    set_states(hass, buy=one_cheap_hour)
    await controlled(hass, calls, main_fuse_kw=11)
    await ev(hass, 7000)
    await hass.async_block_till_done()
    clear(calls)
    hass.states.async_set("sensor.ev_power", "unavailable")
    hass.states.async_set("sensor.load_power", "unavailable")
    await run_minutes(hass, freezer, 10)
    assert all(p <= 3200 for p in powers(calls))


async def test_no_charge_while_the_house_load_was_never_read(hass_tz, calls):
    set_states(hass_tz, buy=one_cheap_hour)
    hass_tz.states.async_set("sensor.load_power", "unavailable")
    await controlled(hass_tz, calls, main_fuse_kw=11)
    assert (CMD, "Forced charge") not in writes(calls)


async def test_a_restart_lowers_a_running_charge(hass_tz, calls):
    hass = hass_tz
    set_states(hass, buy=one_cheap_hour)
    entry = await controlled(hass, calls, main_fuse_kw=11)
    await hass.config_entries.async_unload(entry.entry_id)
    await ev(hass, 7000)
    clear(calls)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert powers(calls) and max(powers(calls)) <= 3200


@pytest.mark.parametrize(
    ("includes_ev", "house", "expected"),
    [(True, 7800, 3200), (False, 800, 3200), (False, 3000, 1000)],
)
async def test_the_car_counts_whether_or_not_the_house_load_has_it(hass_tz, calls, includes_ev, house, expected):
    """11 kW less the house and 7 kW for the car."""
    hass = hass_tz
    set_states(hass, buy=one_cheap_hour)
    hass.states.async_set("sensor.ev_power", "7000", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.load_power", str(house), {"unit_of_measurement": "W"})
    await controlled(hass, calls, main_fuse_kw=11, house_load_includes_ev=includes_ev)
    assert powers(calls)[-1] == expected


async def test_a_house_load_without_the_car_makes_room_when_either_rises(hass_tz, calls):
    hass = hass_tz
    set_states(hass, buy=one_cheap_hour)
    await controlled(hass, calls, main_fuse_kw=11, house_load_includes_ev=False)
    assert powers(calls)[-1] > 4000
    hass.states.async_set("sensor.ev_power", "7000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert powers(calls)[-1] == 3200
    hass.states.async_set("sensor.load_power", "2000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert powers(calls)[-1] == 2000


async def test_no_room_while_a_car_the_house_load_leaves_out_was_never_read(hass_tz, calls):
    set_states(hass_tz, buy=one_cheap_hour)
    hass_tz.states.async_set("sensor.ev_power", "unavailable")
    entry = await controlled(hass_tz, calls, main_fuse_kw=11, house_load_includes_ev=False)
    assert entry.runtime_data.fuse_room_w() == 0
    assert (CMD, "Forced charge") not in writes(calls)


async def test_house_and_total_with_and_without_the_car(hass_tz, calls):
    hass = hass_tz
    set_states(hass)
    entry = await setup(hass)
    planner = entry.runtime_data
    hass.states.async_set("sensor.ev_power", "7", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.load_power", "7800", {"unit_of_measurement": "W"})
    assert (planner.house_w(), planner.total_w()) == (800, 7800)
    planner.conf["house_load_includes_ev"] = False
    hass.states.async_set("sensor.load_power", "800", {"unit_of_measurement": "W"})
    assert (planner.house_w(), planner.total_w()) == (800, 7800)


async def test_the_learned_house_load_is_read_again_when_the_setting_changes(hass_tz, calls, monkeypatch):
    """The recorder has 1.2 kW for the house sensor and 1 kW for the charger."""
    hass = hass_tz
    set_states(hass)
    asked = []

    def statistics(hass, start, end, ids, period, units, types):
        asked.append((ids, units))
        first = int(dt_util.utcnow().timestamp()) // 900 * 900 - 3600
        means = {"sensor.load_power": 1200.0, "sensor.ev_power": 1000.0}
        return {i: [{"start": first + n * 300, "mean": means[i]} for n in range(3)] for i in ids}

    class Recorder:
        async def async_add_executor_job(self, target, *args):
            return target(*args)

    monkeypatch.setattr("homeassistant.components.recorder.get_instance", lambda hass: Recorder())
    monkeypatch.setattr("homeassistant.components.recorder.statistics.statistics_during_period", statistics)
    hass.config.components.add("recorder")
    entry = await setup(hass)
    assert [q["house_kwh"] for q in entry.runtime_data.history] == [0.05]
    await hass.config_entries.async_reload(entry.entry_id)
    assert len(asked) == 1, "stored"
    hass.config_entries.async_update_entry(entry, options={**entry.options, "house_load_includes_ev": False})
    await hass.async_block_till_done()
    await hass.config_entries.async_reload(entry.entry_id)
    assert [q["house_kwh"] for q in entry.runtime_data.history] == [0.3]
    assert asked[-1] == ({"sensor.load_power"}, {"power": "W"})


# ---- removal ------------------------------------------------------------------------------


async def test_removal_lifts_every_limit_and_leaves_no_files(hass_tz, calls, hass_storage, freezer):
    hass = hass_tz
    set_states(hass, sell=-0.1, buy=one_cheap_hour)
    hass.states.async_set(EXPORT, "5000")
    hass.states.async_set(DISCHARGE, "6200")
    hass.states.async_set("sensor.battery_power", "0", {"unit_of_measurement": "W"})
    entry = await controlled(hass, calls, battery_power_entity="sensor.battery_power")
    show(hass, calls)
    await run_minutes(hass, freezer, 14)
    entry.runtime_data._history_store.async_delay_save(lambda: {"quarters": []}, 60)  # as after each quarter
    clear(calls)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    w = writes(calls)
    assert (CMD, "Stop (default)") in w
    assert {(DISCHARGE, 6200), (EXPORT, 5000), (EXPORT_SWITCH, "off")} <= set(w)
    freezer.tick(timedelta(minutes=10))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert not [k for k in hass_storage if k.startswith(DOMAIN)]


async def test_removal_without_control_writes_nothing(hass_tz, calls):
    set_states(hass_tz, sell=-0.1)
    entry = await setup(hass_tz)
    await hass_tz.config_entries.async_remove(entry.entry_id)
    assert writes(calls) == []

"""Setup fills in the entities it finds, and leaves a field empty when it can't tell."""

from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
import voluptuous as vol

from custom_components.sungrow_battery_optimizer.const import DOMAIN
from custom_components.sungrow_battery_optimizer.discovery import find_battery, find_controls, find_sources

W = {"unit_of_measurement": "W", "device_class": "power"}
KWH = {"unit_of_measurement": "kWh", "device_class": "energy_storage"}
PERCENT = {"unit_of_measurement": "%", "device_class": "battery"}
PRICE = {"unit_of_measurement": "kr/kWh"}


@pytest.fixture(autouse=True)
async def noon(hass: HomeAssistant, freezer):
    """12:00 in Copenhagen."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to(datetime(2026, 12, 10, 11, 0, tzinfo=dt_util.UTC))


def day(n: int = 0) -> datetime:
    return dt_util.start_of_local_day(dt_util.now() + timedelta(days=n))


def quarters(start: datetime, value: str = "price", number: float = 1.0, hours: int = 24, key: str = "start") -> list:
    return [{key: (start + timedelta(minutes=15 * i)).isoformat(), value: number} for i in range(hours * 4)]


def add(hass: HomeAssistant, entry, entity: str, state="1", attrs=None, key=None, device=None) -> str:
    """An entity of an integration."""
    domain, object_id = entity.split(".")
    e = er.async_get(hass).async_get_or_create(
        domain,
        entry.domain,
        f"{entry.entry_id}_{object_id}",
        suggested_object_id=object_id,
        translation_key=key or object_id,
        config_entry=entry,
        device_id=device,
    )
    hass.states.async_set(e.entity_id, state, attrs or {})
    return e.entity_id


def integration(hass: HomeAssistant, domain: str) -> MockConfigEntry:
    entry = MockConfigEntry(domain=domain)
    entry.add_to_hass(hass)
    return entry


SUNGROW = {
    "sensor.load_power": ("800", W),
    "sensor.total_dc_power": ("0", W),
    "sensor.battery_level": ("55", PERCENT),
    "sensor.battery_level_nominal": ("60", PERCENT),
    "sensor.battery_charge_nominal": ("7.6", KWH),
    "sensor.battery_power": ("0", W),
    "sensor.battery_capacity_high_precision": ("12.8", KWH),
    "select.ems_mode": ("self_consumption", None),
    "select.battery_forced_charge_discharge": ("stop", None),
    "number.battery_forced_charge_discharge_power": ("0", W),
    "number.battery_max_discharge_power": ("5000", W),
    "number.battery_max_soc": ("100", PERCENT),
    "switch.export_power_limit_mode": ("off", None),
    "number.export_power_limit": ("8000", W),
}


def add_sungrow(hass: HomeAssistant, prefix: str) -> None:
    """An inverter whose entities have IDs of their own."""
    entry = integration(hass, "sungrow_modbus")
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={("x", prefix)})
    for name, (state, attrs) in SUNGROW.items():
        domain, key = name.split(".")
        add(hass, entry, f"{domain}.{prefix}_{key}", state, attrs, key=key, device=device.id)


# ---- the inverter -------------------------------------------------------------------------


async def test_finds_the_sungrow_entities_whatever_they_are_called(hass: HomeAssistant):
    add_sungrow(hass, "roof")
    assert find_battery(hass, "sungrow") == {
        "battery_level_entity": "sensor.roof_battery_level",
        "battery_energy_entity": "sensor.roof_battery_charge_nominal",
        "battery_power_entity": "sensor.roof_battery_power",
        "capacity_entity": "sensor.roof_battery_capacity_high_precision",
        "battery_level_scale": "usable",
        "battery_power_sign": "discharging",
        "capacity_kwh": 12.8,
    }
    assert find_controls(hass, "sungrow") == {
        "ems_mode_entity": "select.roof_ems_mode",
        "forced_cmd_entity": "select.roof_battery_forced_charge_discharge",
        "forced_power_entity": "number.roof_battery_forced_charge_discharge_power",
        "max_discharge_entity": "number.roof_battery_max_discharge_power",
        "export_limit_switch_entity": "switch.roof_export_power_limit_mode",
        "export_limit_entity": "number.roof_export_power_limit",
        "max_soc_entity": "number.roof_battery_max_soc",
    }
    assert find_sources(hass, "sungrow") == {
        "house_load_entity": "sensor.roof_load_power",
        "solar_power_entity": "sensor.roof_total_dc_power",
    }


async def test_finds_the_yaml_packages_sensors_by_their_ids(hass: HomeAssistant):
    for name, (state, attrs) in SUNGROW.items():
        hass.states.async_set(name, state, attrs)
    assert find_battery(hass, "sungrow")["battery_level_entity"] == "sensor.battery_level"
    assert find_controls(hass, "sungrow")["export_limit_switch_entity"] == "switch.export_power_limit"
    assert find_sources(hass, "sungrow")["house_load_entity"] == "sensor.load_power"


async def test_leaves_two_inverters_to_the_user(hass: HomeAssistant):
    add_sungrow(hass, "a")
    add_sungrow(hass, "b")
    assert find_battery(hass, "sungrow") == {}
    assert find_sources(hass, "sungrow") == {}


async def test_an_unavailable_capacity_isnt_filled_in(hass: HomeAssistant):
    add_sungrow(hass, "a")
    hass.states.async_set("sensor.a_battery_capacity_high_precision", "unavailable", KWH)
    found = find_battery(hass, "sungrow")
    assert found["capacity_entity"] and "capacity_kwh" not in found


async def test_other_inverters_battery_is_left_to_the_user(hass: HomeAssistant):
    add_sungrow(hass, "a")
    assert find_battery(hass, "generic") == find_controls(hass, "generic") == {}


@pytest.mark.parametrize(
    "name", ["house_consumption", "home_load", "powerwall_load_power", "inverter_house_consumption_power"]
)
async def test_finds_another_house_load_sensor(hass: HomeAssistant, name):
    hass.states.async_set(f"sensor.{name}", "500", W)
    hass.states.async_set("sensor.dishwasher_power", "5", W)
    hass.states.async_set("sensor.house_consumption_today", "5", KWH)
    hass.states.async_set("sensor.greenhouse_power", "5", W)
    assert find_sources(hass, "generic") == {"house_load_entity": f"sensor.{name}"}
    hass.states.async_set("sensor.other_house_load", "500", W)
    assert find_sources(hass, "generic") == {}, "two that fit"


# ---- solar forecast -----------------------------------------------------------------------


def helios(value: str, p10=None) -> dict:
    rows = quarters(day(), value, 100.0, 48, "datetime")
    return {"forecast": [{**r, "p10": p10} if value == "watts" else r for r in rows]}


def solcast(n: int) -> dict:
    rows = [
        {"period_start": (day(n) + timedelta(minutes=30 * i)).isoformat(), "pv_estimate": 1.0, "pv_estimate10": 0.5}
        for i in range(48)
    ]
    return {"detailedForecast": rows}


async def test_finds_helios_solar_and_not_its_weather(hass: HomeAssistant):
    entry = integration(hass, "helios_forecast")
    add(hass, entry, "sensor.roof_cloud_cover", attrs=helios("cloud_cover"))
    add(hass, entry, "sensor.roof_temperature", attrs=helios("temperature"))
    power = add(hass, entry, "sensor.roof_power_now", attrs=helios("watts"))
    assert find_sources(hass, "generic") == {"solar_forecast_entities": [power]}
    other = integration(hass, "helios_forecast")
    add(hass, other, "sensor.shed_power_now", attrs=helios("watts"))
    assert find_sources(hass, "generic") == {}, "two roofs aren't added up"


async def test_finds_solcast_today_and_tomorrow(hass: HomeAssistant):
    entry = integration(hass, "solcast_solar")
    for n, name in enumerate(("today", "tomorrow", "day_3", "day_4")):
        add(hass, entry, f"sensor.solcast_forecast_{name}", attrs=solcast(n))
    expected = ["sensor.solcast_forecast_today", "sensor.solcast_forecast_tomorrow"]
    assert find_sources(hass, "generic") == {"solar_forecast_entities": expected}
    add(hass, integration(hass, "helios_forecast"), "sensor.roof_power_now", attrs=helios("watts"))
    assert find_sources(hass, "generic") == {"solar_forecast_entities": expected}, "the one with p10"


async def test_finds_a_forecast_of_watts_by_time(hass: HomeAssistant):
    entry = integration(hass, "open_meteo_solar_forecast")
    watts = {(day() + timedelta(hours=h)).isoformat(): 100 for h in range(48)}
    a = add(hass, entry, "sensor.energy_production_today", attrs={"watts": watts})
    add(hass, entry, "sensor.power_production_now", attrs={"watts": watts})
    assert find_sources(hass, "generic") == {"solar_forecast_entities": [a]}, "one is enough"


# ---- prices -------------------------------------------------------------------------------


async def test_finds_stromligning_before_tomorrows_prices_are_there(hass: HomeAssistant):
    entry = integration(hass, "stromligning")
    for i, key in enumerate(("current_price_vat", "current_price_ex_vat", "spotprice_vat", "distribution_vat")):
        add(hass, entry, f"sensor.power_{key}", attrs={**PRICE, "prices": quarters(day(), number=i)}, key=key)
    add(hass, entry, "binary_sensor.power_tomorrow_available_vat", "off", key="tomorrow_available_vat")
    assert find_sources(hass, "generic") == {
        "buy_price_entities": ["sensor.power_current_price_vat", "binary_sensor.power_tomorrow_available_vat"]
    }
    add(
        hass,
        entry,
        "sensor.power_production_price_vat",
        attrs={**PRICE, "prices": quarters(day(), number=0.2)},
        key="production_price_vat",
    )
    assert find_sources(hass, "generic")["sell_price_entities"] == ["sensor.power_production_price_vat"]


async def test_finds_nord_pool_and_export_prices(hass: HomeAssistant):
    raw = {"raw_today": quarters(day(), "value"), "raw_tomorrow": []}
    entry = integration(hass, "nordpool")
    add(hass, entry, "sensor.nordpool_kwh_dk1_dkk", attrs={"unit_of_measurement": "DKK/kWh", **raw})
    assert find_sources(hass, "generic") == {"buy_price_entities": ["sensor.nordpool_kwh_dk1_dkk"]}
    hass.states.async_set("sensor.export_price", "1", {**PRICE, "raw_today": quarters(day(), "value", 0.3)})
    hass.states.async_set("sensor.grid_tariff", "1", {**PRICE, "raw_today": quarters(day(), "value", 0.1)})
    assert find_sources(hass, "generic") == {
        "buy_price_entities": ["sensor.nordpool_kwh_dk1_dkk"],
        "sell_price_entities": ["sensor.export_price"],
    }


async def test_prices_that_differ_are_left_to_the_user_and_copies_are_not(hass: HomeAssistant):
    entry = integration(hass, "nordpool")
    add(hass, entry, "sensor.nordpool", attrs={**PRICE, "raw_today": quarters(day(), "value")})
    hass.states.async_set("sensor.a_copy", "1", {**PRICE, "raw_today": quarters(day(), "value")})
    assert find_sources(hass, "generic") == {"buy_price_entities": ["sensor.nordpool"]}
    hass.states.async_set("sensor.with_tariffs", "1", {**PRICE, "raw_today": quarters(day(), "value", 2.0)})
    assert find_sources(hass, "generic") == {}


@pytest.mark.parametrize(
    "attrs",
    [
        {"unit_of_measurement": "EUR/MWh", "prices": True},
        {"unit_of_measurement": "kr/m³", "prices": True},
        {"unit_of_measurement": "kr/kWh", "prices": False},
    ],
)
async def test_ignores_other_units_and_old_prices(hass: HomeAssistant, attrs):
    hass.states.async_set("sensor.x", "1", {**attrs, "prices": quarters(day(0 if attrs["prices"] else -3))})
    assert find_sources(hass, "generic") == {}


# ---- in the flow --------------------------------------------------------------------------


def shown(result) -> dict:
    """What the form is filled in with."""
    out = {}
    for k in result["data_schema"].schema:
        if k.description and "suggested_value" in k.description:
            out[str(k)] = k.description["suggested_value"]
        elif not isinstance(k.default, vol.Undefined):
            out[str(k)] = k.default()
    return out


async def test_setup_works_by_only_pressing_submit(hass: HomeAssistant):
    add_sungrow(hass, "roof")
    add(hass, integration(hass, "nordpool"), "sensor.nordpool", attrs={**PRICE, "raw_today": quarters(day(), "value")})
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    for step in ("user", "sources", "battery", "planning", "inverter"):
        assert r["step_id"] == step and not r["errors"]
        r = await hass.config_entries.flow.async_configure(r["flow_id"], shown(r))
    options = r["options"]
    assert options["buy_price_entities"] == ["sensor.nordpool"]
    assert options["battery_level_scale"] == "usable" and options["capacity_kwh"] == 12.8
    assert options["max_discharge_entity"] == "number.roof_battery_max_discharge_power"


async def test_what_the_user_empties_or_changes_stays_that_way(hass: HomeAssistant):
    add_sungrow(hass, "roof")
    hass.states.async_set("sensor.price", "1", {**PRICE, "raw_today": quarters(day(), "value")})
    hass.states.async_set("sensor.mine", "1", W)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], shown(r))
    assert shown(r)["solar_power_entity"]
    r = await hass.config_entries.flow.async_configure(
        r["flow_id"], {"buy_price_entities": ["sensor.price"], "house_load_entity": "sensor.mine"}
    )
    battery = {k: v for k, v in shown(r).items() if k != "battery_energy_entity"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], battery)
    for _ in range(2):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], shown(r))
    assert r["options"]["house_load_entity"] == "sensor.mine"
    assert not {"solar_power_entity", "battery_energy_entity"} & r["options"].keys()

    entry = r["result"]
    r = await hass.config_entries.options.async_init(entry.entry_id)
    assert "solar_power_entity" not in shown(r), "Configure doesn't fill it in again"

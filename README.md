# Sungrow Battery Optimizer

An open-source, local alternative to 1KOMMA5° Heartbeat for Home Assistant. It plans when to charge your home battery from the grid and how far to let it discharge, from dynamic electricity prices, your solar forecast and your house's own consumption. Everything runs inside Home Assistant, and every input is yours to pick.

Supported inverters:

- **Sungrow** SHx hybrid inverters, through the Sungrow SHx Modbus integration
- **FoxESS** hybrid inverters, through the FoxESS - Modbus integration: **beta**, see [FoxESS](#foxess) for which models
- **Huawei** SUN2000 inverters with a battery, through the Huawei Solar integration: **beta**, see [Huawei](#huawei)
- **Others** through the generic adapter, where you pick the entities

**Beta** means the commands follow the maker's integration and are tested against a simulated inverter, but not yet confirmed on a real one. Leave **Control** off for the first days, watch the first grid charge, and please [report](https://github.com/tristangrichard/ha-sungrow-battery-optimizer/issues) how it went.

It starts in **shadow mode**: it plans and publishes what it would do, and touches nothing until you turn on **Control**.

> [!WARNING]
> **Use at your own risk.** This integration controls your inverter and battery. It comes without any warranty, and the author is not liable for damage, lost warranty, costs or lost savings from using it (see the [license](LICENSE)). Check that your inverter and battery allow this kind of control, and keep an eye on it after setup and updates. It is a private project, not affiliated with or endorsed by Sungrow, FoxESS, Huawei or 1KOMMA5°.

## Features

- **Reduces energy cost.** Every quarter of an hour it finds the cheapest way to run the battery over all known prices (today, and tomorrow once published), using dynamic programming over the battery level. It counts charge and discharge losses, a wear cost per kWh (5% of the average buy price, so it fits any currency, unless you set an amount), and the value of energy still stored when the prices run out. It compares the plan with plain self-consumption and publishes the estimated saving.
- **Counts what the battery saves.** With a battery power sensor, it keeps a running total, and daily, monthly and yearly totals, of the money the battery really saved: the price of the grid power it replaced, less what the stored energy cost. It measures the battery itself, so it also counts in shadow mode.
- **Plans from prices and production.** It reads buy and sell prices, the solar forecast (pessimistic p10 where available) and a house-load profile it learns from your own history. That profile is the average per quarter of the day over the last 14 days, scaled to how much your house uses in total: with the house load percentile at 60 (the default) each six-hour part of the day is planned a little busier than a typical one. The percentile is of those totals, so it works the same for a steady house and one with short, heavy loads.
- **Grid charging in planned windows.** Each window is sent at one power and stops when the battery reaches the window's target or when the window ends. When the next window starts as one ends, it carries straight on without a stop.
- **Summer limit (optional).** Turn on `switch.<name>_summer_limit` to keep the battery from sitting full all summer: its highest level goes gradually down to 80% and back, with a full charge two to three times a month to balance the cells. Off by default.
- **Gentle charging (optional).** Turn on `switch.<name>_gentle_charging` to spare the battery: grid charges are spread over more hours at lower power while prices are close to each other, and still run at high power when a short cheap spell makes it worth it. It costs slightly more. Off by default.
- **Holds the battery when that is cheaper.** When the grid costs less now than the stored energy is worth later, it sets the discharge limit to 10 W (0 A on FoxESS, 0 W on Huawei) so the house runs on the grid. It also limits discharge to a planned power where that is cheaper.
- **Limits battery discharge while the car charges.** While an EV charger draws power, the battery is held at a 10 W discharge limit so it never feeds the car, and the plan is redone when charging starts or stops. Car charging itself is not planned: leave that to your EV integration (for example EV Smart Charging).
- **Limits export when the export price is low.** While the export price is at or below a threshold you set (0.02 per kWh by default), export is limited to 0 W, so surplus solar isn't paid away at negative prices. When the price rises, the limit goes back to exactly what it was. This has its own switch.
- **Charges as much as pays off, whenever that is.** There are no fixed charging hours. Every quarter the plan weighs all known prices against the use and solar it expects, so it fills up before a long expensive stretch, buys less when only a few hours are expensive, and waits for the afternoon when that is cheaper than the night.
- **No-discharge window.** If your inverter refuses to discharge at certain hours (for example a discharge schedule set in iSolarCloud), the planner plans around them. It can read the inverter's own schedule from sensors and follow it when it changes, or you type in the hours.
- **Main fuse.** With a main fuse limit set, the battery never gets more charge power than the fuse leaves after the house and the car. That is checked every minute and whenever the car's or the house's power changes: a running charge is lowered at once, paused when there is too little left, and raised again after five minutes with more room. While the car or house reading is missing, the last one counts. The car must be counted for this: set the charger's power sensor, and whether the house load includes it.
- **Your inverter's own limits stay yours.** Before it limits discharge or export, it reads and saves what the inverter holds, and puts exactly that back afterwards, also after a restart or when you remove the integration. It writes nothing while there is nothing to limit, and leaves an entity alone while it can't be read.
- **Planned and past decisions exposed.** The plan (every quarter, and grouped into segments) and today's decisions, with the battery level at the start and end of each, are published as sensor attributes for dashboards.
- **Robust writes.** A value written to the inverter is re-sent until the inverter reads it back, for up to 15 minutes. A value that has been confirmed is never re-sent, so your manual changes stay.
- **Restarts.** It plans again as soon as prices, battery and load are available after a restart. A running charge is stored and carried on.
- **Master switch.** One switch turns the whole integration off. It then stops planning, ends any charge it started and puts the inverter's own limits back.

## What you need

- **An inverter integration.** For Sungrow hybrid inverters, use [Sungrow Modbus](https://github.com/mkaiser/Sungrow-SHx-Inverter-Modbus-Home-Assistant), as the integration or as its older YAML package (`modbus_sungrow.yaml`). It provides the EMS mode, forced charge/discharge command, forced power, battery max discharge power and export power limit entities the Sungrow adapter writes. For FoxESS, use [FoxESS - Modbus](https://github.com/nathanmarlor/foxess_modbus). For Huawei, use [Huawei Solar](https://github.com/wlcrs/huawei_solar) with elevated permissions turned on. Any other inverter works through the generic adapter if it has a forced-charge switch or select and a max discharge power number.
- **A price integration that publishes a price list in its attributes.** For example [Strømligning](https://github.com/MTrab/stromligning) (Denmark: buy prices with tariffs, and sell prices once "Include sale prices for surplus production" is turned on in its options). Nord Pool (`raw_today`/`raw_tomorrow`) and Energi Data Service work too.
- **A solar forecast integration.** For example [Helios](https://github.com/ReikanYsora/Helios) (its `forecast` attribute with p10), or Solcast, Forecast.Solar or Open-Meteo Solar Forecast. A forecast is optional: without one, the plan assumes no solar.
- **A house load power sensor.** This is consumption in W or kW, best the total with everything in it. If you have an EV charger, also give its power sensor. If the house load leaves the charger out, turn off **House load includes the EV charger**. Otherwise the main fuse limit and the learned house load are wrong.
- **A battery level sensor.** It must be in %, with either 0% = empty or 0% = reserve (Sungrow's `battery_level` counts from the reserve).
- **A battery power sensor** (optional, for the savings counter). One sensor for both charging and discharging, such as Sungrow's `battery_power`. Also set the solar power sensor, so solar and grid charging are told apart.

## Installation

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=tristangrichard&repository=ha-sungrow-battery-optimizer&category=integration)

### Home Assistant Marketplace (2026.11 and later)

1. Select the button above, or go to **Settings → Marketplace** and search for **Sungrow Battery Optimizer**.
2. Open it and select **Install**.
3. Go to **Settings → Devices & services → Add integration → Sungrow Battery Optimizer**. If it isn't listed yet, restart Home Assistant first.

### HACS (before 2026.11)

1. Open [this link](https://my.home-assistant.io/redirect/hacs_repository/?owner=tristangrichard&repository=ha-sungrow-battery-optimizer&category=integration), or search for **Sungrow Battery Optimizer** in HACS.
2. Download it and restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration → Sungrow Battery Optimizer**.

### Manually

Copy `custom_components/sungrow_battery_optimizer` into your `config/custom_components`, restart Home Assistant and add the integration as above.

Home Assistant 2026.2 or later is required.

## Setup

The setup flow has five steps. Everything can be changed later under **Configure**.

| Step | Settings |
| --- | --- |
| Inverter and name | Sungrow (default), FoxESS (beta), Huawei (beta) or another inverter |
| Prices, solar and load | Buy price entities, sell price entities, solar forecast entities, house load, EV charger power, whether the house load includes the charger, solar power |
| Battery | Level sensor and its scale, stored-energy sensor, battery power sensor and its direction, capacity (fixed or a sensor), reserve, max charge and discharge power, lowest grid charge power, charge and discharge efficiency |
| Planning | Wear cost, no-discharge window, discharge window sensors (see below), main fuse, solar safety factor, house load percentile, house load while learning, EV threshold, export limit price |
| Inverter entities | The entities the adapter writes |

### What setup fills in for you

Setup looks for entities that fit and fills them in. Check them before you save. Where several fit and nothing tells them apart, the field is left empty for you.

| Setting | Where it looks |
| --- | --- |
| Inverter entities, battery sensors, house load and solar power | The Sungrow Modbus integration, also if you renamed the entities, or the YAML package's entity IDs. With two inverters, you pick the sensors, and the inverter entities show the standard IDs. |
| The same for FoxESS | The FoxESS - Modbus integration, also if you renamed the entities. The reserve comes from Min SoC (On Grid). With two inverters, you pick everything; with two batteries, the level sensor. |
| The same for Huawei | The Huawei Solar integration, also if you renamed the entities. The house load is only found with an EMMA or SDongle: otherwise pick your own sensor. With batteries on two inverters, you pick everything. |
| House load and solar power from elsewhere | The only power sensor with a name like `house_consumption`, `home_load`, `load_power`, `pv_power` or `solar_production` |
| Solar forecast | Helios, Solcast, or another sensor with a forecast in a supported format. One with p10 values comes first. Forecasts for several roofs are not added up, so pick those yourself. |
| Prices | Strømligning's price including VAT and tariffs, or another sensor in a currency per kWh that lists today's prices per quarter or hour, such as Nord Pool. A name with `export`, `sell` or `production` counts as a sell price. |

The EV charger is never filled in: with the wrong sensor, the battery could end up feeding the car. Setup says nothing about whether a price includes tariffs and taxes, so check that for prices from Nord Pool and the like. Under **Configure**, only the discharge window sensors are filled in, so fields you left empty stay empty.

Each step checks what you enter before moving on, during setup and under **Configure**:

- Numbers must be in their range (a capacity of 0 or below is refused, for example).
- Every entity you pick must exist. The battery level must read 0–100 (in %), and the stored-energy and capacity sensors must be in kWh or Wh and not below 0. A sensor that is unavailable at that moment is not checked.
- The lowest grid charge power can't be above the maximum charge power.
- A typed no-discharge window needs both a start and an end, and they must differ.
- Discharge window sensors must hold a window like `16:00-24:00`.
- A select's two options (charge and stop) must both be given, must differ and must be options the select offers.

The efficiencies default to 94% for charging and 95% for discharging. A lower discharge efficiency makes the plan hold the battery back more often.

### The inverter's discharge schedule

If your inverter only discharges the battery at certain hours, pick the sensors that show those hours under **Planning**. The [Sungrow Modbus integration](https://github.com/mkaiser/Sungrow-SHx-Inverter-Modbus-Home-Assistant) has them where the inverter reports its schedule, and with one such inverter the fields are filled in for you. Check them and save.

- **Discharge windows:** sensors with a window each, like `16:00-24:00`. Outside the windows, the plan doesn't count on the battery.
- **Weekend discharge windows** and **Weekend schedule on:** the same for Saturday and Sunday, used while the weekend schedule is on. Otherwise the weekend follows the windows above.

A changed window gives a new plan right away. While the sensors can't be read, the last known windows count. With window sensors chosen, the typed no-discharge hours are removed and their fields are hidden. Empty the sensor fields and save, and they come back the next time you open the page. A window that starts and ends at the same time is unused, and if all of them are, the battery may discharge at any time. The planner only reads the schedule and never changes it. The `no_discharge_source` attribute of `sensor.<name>_plan` shows which one is in use (`inverter` or `options`).

## Entities

| Entity | What it shows |
| --- | --- |
| `switch.<name>_enabled` | Master switch. Off: nothing is planned or written, and the inverter is handed back. |
| `switch.<name>_control` | Off (default) is shadow mode. On: the planner writes to the inverter. |
| `switch.<name>_grid_charging` | Off: no grid charges start, and a running one stops. |
| `switch.<name>_gentle_charging` | On: grid charges run at lower power where that costs little. Off (default): the cheapest plan, usually at full power. |
| `switch.<name>_summer_limit` | On: the highest battery level goes down to 80% in summer (see below). Off by default. The attributes show the highest level today, whether the limit is lifted to balance the cells, and when the battery was last full. Only there when the inverter's highest battery level is set under **Configure**. |
| `switch.<name>_export_limiting_at_low_prices` | Limit export to 0 W while the export price is at or below the threshold. |
| `number.<name>_house_load_percentile` | How busy a day to plan for: 50 is a typical one, 60 the default, 100 your busiest recent one. Moving it makes a new plan right away. It is the same setting as in the options. |
| `number.<name>_gentle_charging_minimum_power` | With gentle charging on, grid charges run at no less than this. Between the lowest grid charge power and the maximum charge power from the options; a third of the maximum by default. Moving it makes a new plan right away. Higher gives shorter, faster charges. Lower allows slower ones where prices and time make room for it. |
| `sensor.<name>_current_action` | Self-consumption, charge from grid, hold, limited discharge, export solar or sell. The attributes give the reason, the discharge limit, whether export is limited and the battery level. |
| `sensor.<name>_next_charge_window` | Start of the next grid charge. The attributes give its end, target, power and maximum price, and every planned window. |
| `sensor.<name>_plan` | When the plan was made. The attributes give every quarter (action, power, prices, battery level, solar, load) and segments. |
| `sensor.<name>_decisions_today` | Number of decisions today. The attributes give `past` (each decision with its start, end, reason and level from/to) and `planned` (upcoming segments). |
| `sensor.<name>_estimated_savings_vs_self_consumption` | Plan cost against plain self-consumption, over the planned hours. |
| `sensor.<name>_total_saved` | Money the battery has saved since you set the battery power sensor (see below). The attributes give the energy delivered, the average price avoided, the average cost of that energy, the cost of what is stored now and the wear cost. |
| `sensor.<name>_saved_today`, `_saved_this_month`, `_saved_this_year` | The same for the current day, month and year. They start again from 0 at local midnight, on the 1st and on 1 January. |
| `sensor.<name>_discharge_limit` | The discharge limit for now. |

### Planning for a busy day

The plan expects a normal day from your last 14 days. If you know you will use much more, for example when you have guests, raise the house load percentile the evening before, so the battery can charge more during the cheap night. Set it back afterwards, by hand or with an automation:

```yaml
alias: Battery - back to a normal day
triggers:
  - trigger: time
    at: "22:00:00"
actions:
  - action: number.set_value
    target:
      entity_id: number.battery_house_load_percentile
    data:
      value: 60
```

This one resets it every evening at 22:00, so raise it after that time.

### How savings are counted

The savings sensors compare with having no battery, every minute:

- **Charging** adds to the cost of the stored energy: grid power at the buy price, and solar at the export price it would have earned. Charging losses are included.
- **Discharging** saves the buy price of what the house receives, less the average cost of that energy. The inverter's own draw counts too while the battery covers it (up to 200 W beyond what the house uses), because the grid supplies it when the battery rests. It doesn't count while solar covers the house. Exported battery energy counts at the sell price.
- The totals **can fall**, when stored energy is used at a lower price than it cost.
- **Not counted:** energy already in the battery when counting starts (or that arrived while Home Assistant was off), as its cost isn't known. It is assumed to be used first.
- **Not deducted:** battery wear, shown as the `wear_cost` attribute, and the inverter's own draw while the battery rests.

### Dashboard entities

Two more sensors carry the plan in a shape that is easy to use in dashboard cards (markdown, mushroom, plotly):

| Entity | What it shows |
| --- | --- |
| `sensor.<name>_grid_charge_plan` | State: number of planned grid charge windows. `windows`: `[{start, end, target_soc, power_w}]` (UTC ISO times), plus `controller` (`optimizer` while Control is on, otherwise `shadow`). |
| `sensor.<name>_plan_summary` | State: what the battery does now and why, in plain English. `lines` (the next 24 hours), `past` (earlier today), `log`, `controller`, `planned_at`. |

### Dashboard example

![Example dashboard: switches, current action, savings, the plan in words and a chart of price and planned battery level](docs/dashboard-example.png)

[`examples/dashboard.yaml`](examples/dashboard.yaml) is the view above, ready to paste: open a dashboard, **Edit dashboard → ⋮ → Raw configuration editor**, and add it under `views:`. Apart from your price sensor in the chart, it uses only this integration's entities, so it works with any price and inverter setup:

- **Tiles** for the Control, Grid charging and export limiting switches, the current action, discharge limit, next grid charge and its target, and the savings counters.
- **The planned grid charges** from `sensor.<name>_grid_charge_plan`, one line per window with its target and power.
- **A chart** from midnight to the end of the plan: the buy price per quarter, coloured from cheap (green) to expensive (red), the battery level so far and the planned level (dotted), both with 0% at the reserve, and the planned grid charges (shaded). The future comes from the `steps` of `sensor.<name>_plan`; the past prices come from your own price sensor, so replace `sensor.electricity_price` with it. It needs [Plotly Graph Card](https://github.com/dbuezas/lovelace-plotly-graph-card); leave the card out if you don't use it.
- **The plan in words** from `sensor.<name>_plan_summary`: what the battery does now and next, and why, with what it did earlier today folded away.

The example assumes the integration is named "Battery Optimizer", the default. With another name, replace `battery_optimizer_` with your own prefix.

Large attributes (the plan's steps, decisions, windows, lines) are kept out of the recorder.

## Services

| Service | What it does |
| --- | --- |
| `sungrow_battery_optimizer.plan_now` | Plans again now and carries the plan out. |
| `sungrow_battery_optimizer.enable_control` | Lets the planner drive the inverter. |
| `sungrow_battery_optimizer.disable_control` | Back to shadow mode: ends a charge the planner started and puts the inverter's own discharge and export limits back. |

Each service takes an optional `config_entry_id`. Leave it empty to act on every planner.

## Shadow mode

With **Control** off, the planner does everything except write: it plans each quarter, decides when charges would start and stop, works out the discharge limit and export limit, and logs its decisions. Run it like that next to your current automations for a few days and compare. When you turn **Control** on, a charge the shadow plan is in the middle of goes out straight away. When you turn it off, a charge it started is stopped and the inverter's own discharge and export limits come back.

Only let one thing drive the inverter. If your own automations also set the EMS or work mode, the forced charge command or the discharge and export limits, turn those off before you turn on Control, and check that the discharge and export limits hold their normal values: those are what the planner goes back to.

## Adapters

The planner doesn't know which inverter you have. It decides what the battery should do, in W and %, and the adapter for your inverter turns that into what its integration takes.

### Sungrow

These are written through the [Sungrow Modbus](https://github.com/mkaiser/Sungrow-SHx-Inverter-Modbus-Home-Assistant) entities. The defaults are the YAML package's entity ids, which the integration keeps if you choose "Keep the old IDs". You can change each entity id during setup.

The integration's dropdowns hold short codes where the YAML package's hold text. The adapter sends whichever the dropdown offers, so you can switch between the two without changing anything here.

| Command | Writes |
| --- | --- |
| Start or change a grid charge | `select.ems_mode` → `forced` (`Forced mode`), `select.battery_forced_charge_discharge` → `charge` (`Forced charge`), `number.battery_forced_charge_discharge_power` → W |
| Stop | `select.battery_forced_charge_discharge` → `stop` (`Stop (default)`), `select.ems_mode` → `self_consumption` (`Self-consumption mode (default)`), forced power → 0 |
| Discharge limit | `number.battery_max_discharge_power` → W (10 W holds the battery); then back to what it was |
| Export limit | `number.export_power_limit` → 0 and `switch.export_power_limit` on; then both back to what they were |

### FoxESS

Beta. These are written through the [FoxESS - Modbus](https://github.com/nathanmarlor/foxess_modbus) entities, which setup finds for you.

| Command | Writes |
| --- | --- |
| Start or change a grid charge | `number.force_charge_power` → kW, `select.work_mode` → `Force Charge` |
| Stop | `select.work_mode` and `number.force_charge_power` → back to what they were |
| Discharge limit | `number.max_discharge_current` → A (0 A holds the battery); then back to what it was |
| Export limit | `number.export_power_limit` → 0, then back to what it was. Only where your model has it. |

Good to know:

- **Models:** the inverter needs a Work Mode select with `Force Charge`, and a Max Discharge Current number. The H1 over LAN, AIO-H3, Kuara H3 and H1-US don't have both, so they can't be controlled.
- **The discharge limit is in A**, so it is worked out from the battery voltage when the limit changes. It can be a few percent off as the voltage moves.
- **Keep the work mode on Self Use:** the plan counts on the battery running the house. Another mode is put back as it was after each grid charge.
- **Solar during a grid charge:** on some models, Force Charge takes grid power before solar, so solar production can drop while it runs. See the integration's [supported features](https://github.com/nathanmarlor/foxess_modbus/wiki/Supported-Features).
- **If Home Assistant stops during a charge**, the inverter goes to Back-up mode until the planner is running again.
- **Turn off the inverter's own charge periods and mode scheduler**, so only one thing drives it.
- **The H3 has no sensor for the total house load**, only one per phase. Add the three up in a helper (**Combine the state of several sensors**) and pick that.

### Huawei

Beta. Grid charges go through the actions of [Huawei Solar](https://github.com/wlcrs/huawei_solar), and its **Forcible charge** sensor shows whether they arrived.

| Command | Does |
| --- | --- |
| Start or change a grid charge | `huawei_solar.forcible_charge` with the power in W and the time left plus 5 minutes |
| Stop | `huawei_solar.stop_forcible_charge` |
| Discharge limit | The battery's maximum discharging power number → W (0 W holds the battery); then back to what it was |

Good to know:

- **Elevated permissions** must be turned on in the Huawei Solar integration (**Reconfigure**), or it can't control the battery.
- **If Home Assistant stops during a charge**, the inverter ends it by itself, 5 minutes after the planned end.
- **Export isn't limited** at low prices, and the **summer limit** doesn't work: Huawei's highest battery level can't go below 90%.
- **With an EMMA**, Huawei Solar may refuse to control the battery, because the EMMA manages it.
- **Turn off the inverter's own charge periods**, so only one thing drives it.

### Generic

Pick these entities yourself:

- a **forced charge** switch or input boolean (on/off), or a select (with the option that charges and the option that stops);
- an optional **charge power** number in W;
- a **max discharge power** number in W;
- optionally, a **highest battery level** number in % (100 = full), for the summer limit;
- optionally, an **export power limit** number in W (set to 0, then back to what it was) and/or an export limit switch.

## Summer limit

A battery ages faster while it sits full, and in summer it can be full most of the day. With `switch.<name>_summer_limit` on, the highest battery level follows the season:

| Period | Highest level |
| --- | --- |
| 1 March to 1 June | Evenly down from 100% to 80% |
| 1 June to 1 September | 80% |
| 1 September to 1 December | Evenly back up to 100% |
| 1 December to 1 March | 100% |

South of the equator it's six months later.

**Balancing:** the battery's own electronics balance the cells when it is full. So 12 days after it was last full, the limit is lifted until the battery has been full for an hour, and for the rest of that day. That is two to three times a month. It waits for sun, or for a grid charge that pays off anyway: it never buys power just to balance.

**How it works:** it writes the inverter's highest battery level (Sungrow's `number.battery_max_soc`, FoxESS's `number.max_soc`), so solar charging stops there too, and the plan counts on the smaller battery. That needs Control on. When the limit doesn't apply, or you turn off the switch or Control, the inverter gets back the level it had. If you set a lower maximum in the inverter yourself, it's never raised above that.

**The levels you see:** Sungrow's `battery_level` counts from the inverter's lowest to its highest level, so it shows 100% when the battery is at the 80% limit. `battery_level_nominal` shows 80%. Either works as the battery level sensor: pick the scale "0% = reserve" for the first and "0% = empty" for the second.

## How the plan works

Every quarter it builds one row per quarter from now until the last known price: buy and sell price, solar forecast, and the house-load estimate. For the current quarter it uses the measured house load. On top of the house load it adds the inverter's own draw, measured as what the battery gives beyond the house's use while it runs the house (the `inverter_draw_w` attribute of `sensor.<name>_plan`). That needs a battery power sensor and half an hour of discharging; until then it is 0. It then searches for the cheapest path over the battery level, within the power limits, the reserve, the no-discharge window and the main fuse. It never plans selling from the battery.

With gentle charging on, a kWh from the grid counts up to 2% of the average price extra while planning, in proportion to the charge power and never less than at the power of `number.<name>_gentle_charging_minimum_power` (a third of full power by default). That only steers the choice: the published cost is what you pay. Each charge window then runs at its average power, so it takes the whole window, or at the minimum power if that is higher. Only the main fuse can bring a charge below it.

Every kWh taken out of the battery counts a wear cost: 5% of the average of the known buy prices, or the amount you set under Planning. The `wear_cost_per_kwh` attribute of `sensor.<name>_plan` shows what the plan used.

Starting a grid charge counts as much as 0.05 kWh at the average of the known buy prices. Topping up a nearly full battery is slow and wasteful, so using a little and buying it straight back rarely pays, and one long charge beats several short ones. This also only steers the choice. A charge that goes on where prices jump is split there, so a little at the dear end doesn't run at the power of the cheap hours.

Energy still stored at the end of the plan is valued at the plan's cheapest price divided by the charge efficiency.

## Removing it

Delete the integration under **Settings → Devices & services**. If it is in control, it first ends a charge it started and puts the inverter's own discharge limit, export limit and highest battery level back to what they were.

- **Sungrow** goes to self-consumption with a forced power of 0. **FoxESS** gets its work mode and charge power from before the charge. **Huawei** goes back to its own working mode.
- **The inverter must be reachable** at that moment, as the values are sent once. To be sure, turn off **Control** first, check the values, then delete.

## Reporting a problem

[Open an issue](https://github.com/tristangrichard/ha-sungrow-battery-optimizer/issues) with what you expected, what happened and when, and attach:

1. **The diagnostics file:** **Settings → Devices & services → Sungrow Battery Optimizer → ⋮ → Download diagnostics**. It holds your settings, the entities you picked and what they show, the plan, today's decisions, and the last 300 commands and confirmations since Home Assistant started. Download it before you restart.
2. **A debug log**, if you can make the problem happen again: on the same page, choose **Enable debug logging**, wait for the problem, and turn it off again. The log then downloads. It shows every decision, every command sent and whether the inverter took it.

Look through both before you post them: they contain your entity IDs, prices and power use.

## Development

```bash
uv venv -p 3.13 .venv && uv pip install -p .venv -r requirements_test.txt
.venv/bin/pytest
```

**Adding an inverter:** everything about a maker is in one file in `custom_components/sungrow_battery_optimizer/inverters/`. Write a class that extends `Adapter`, add it to `INVERTERS` in that folder's `__init__.py`, and name it in `strings.json` and `translations/en.json`.

**Existing setups must keep working.** `tests/test_upgrade.py` runs setups saved by release 0.20.0 and compares the settings, entities and every command sent with what that release did. Never change the integration's domain, an adapter's key or an entity's unique ID.

## License

[MIT](LICENSE): provided "as is", without warranty or liability.

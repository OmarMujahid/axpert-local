# Settings guide: solar first, grid only as backup

Many people put a manual switch on the inverter's grid input: down = solar and battery only, up = grid. It works, but with the switch down the house **goes dark when the battery runs out at night**, even with the grid right there. And the inverter (and this dashboard) can't see the grid at all.

The inverter can do the switching itself. Leave the grid connected and set it to use solar and battery first, falling back to the grid only when the battery is low.

## What the settings do

| Program | Setting | Means |
|---|---|---|
| **01** | **SBU** | **S**olar first, then **B**attery, **U**tility (grid) only as backup |
| **16** | **Only Solar** or **Solar first** | Who may charge the battery — see below |
| **12** | e.g. **20–40%** | Battery down to this → the house switches to grid |
| **13** | e.g. **55–60%** | Solar refilled the battery to this → back to battery |
| **29** | e.g. **10%** | Floor in a blackout: never drain below this |

Keep **12 above 29**, and leave a real gap between **12 and 13** so it doesn't flip back and forth.

**Picking 12:** it's what's left in the battery when the grid takes over — so it's your buffer if the grid then cuts. With long, unpredictable outages, go higher (e.g. 40%: on a 5 kWh battery that's ~1.5 kWh, a night at ~200 W).

**Picking 16:**

| Setting | Grid charges the battery | Trade-off |
|---|---|---|
| **Only Solar** | Never | Lowest grid use, but after hitting 12 the battery waits for the sun |
| **Solar first** | Only while the house is on grid; mostly at night, and some units also top up weak daytime solar | The battery is refilled to 13 for the next outage |
| Solar + Utility | Both, any time | Most grid use |

Charger priority only matters while the house is on grid. On battery, only solar can charge. Program **11** caps the grid charging current (30 A default ≈ 1.5 kW at 48 V).

With a lithium battery that talks to the inverter (battery type *LIb*), programs 12, 13 and 29 are **percentages**, and the battery's BMS sets the charge voltages and current. With lead-acid or *User-defined* they're **volts** — use your battery's datasheet.

## A typical day

| When | House runs on | Battery |
|---|---|---|
| Day | Solar (battery tops up any shortfall) | Charging from surplus sun |
| Evening | Battery | Draining |
| Hits program 12 | **Grid, automatically** | Recharged by solar (and the grid, with *Solar first*) |
| Back to program 13 | Solar and battery again | In use |
| Blackout | Battery down to program 29 | Draining |

On battery, the house takes solar power **directly** and the battery covers the difference. **On grid, the house runs straight off the grid** and solar can only charge the battery — nothing is wasted, it just goes into the battery instead.

## Doing it on the screen

Typical Axpert VM III front panel: **ESC/USB** top left, **▲ ▼ ↵** on the right.

1. **Hold ↵ for 3 seconds** → setup mode (a program number appears)
2. **▲/▼** to the program → **↵** → **▲/▼** to the value → **↵**
3. In this order: **29**, then **12**, then **13**, then **01**, then **16**
4. **ESC** to leave

Write down each old value first so you can undo.

**Order matters:** change the settings **before** you connect the grid. With the default "Utility first", connecting the grid moves the house onto it immediately.

## Check it took

```bash
./venv/bin/python axpert.py --raw QPIRI QOPPT QCHPT
```

In `QPIRI`, field 17 (output priority) should be `2` and field 18 (charger priority) `3` for Only Solar or `1` for Solar first. The 24 hourly values in `QOPPT`/`QCHPT` should match. Programs 12, 13 and 29 aren't reported in percent over this protocol (QPIRI still shows old voltage values), so check those on the screen — a value that didn't save is easy to miss — — and copy them into `config.json` (`battery_reserve_percent`, `battery_return_percent`, `battery_cutoff_percent`) so the dashboard's estimates match.

Then connect the grid. The dashboard should show **Grid: Ready** while staying **On battery**.

## Also worth turning on

**06** auto-restart after overload and **07** auto-restart after over-temperature are often off by default. Off means a fault leaves the house dark until someone resets the inverter by hand.

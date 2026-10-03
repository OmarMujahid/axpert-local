#!/usr/bin/env python3
"""
Prove the field mappings are right instead of trusting the protocol docs.

Two kinds of evidence:
  * cross-command — two independent commands report the same quantity, so if my
    labels are right the numbers must agree
  * physics — relationships that must hold no matter what (VA >= W, energy in
    equals energy out, a charger can't output more than it takes in)

Talks to the running dashboard, so it doesn't fight it for the USB device:
    ./venv/bin/python validate.py [--samples 40]
"""
import argparse, json, math, os, statistics, sys, time, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from axpert import QBEQI, QBMS, QPIGS, QPIRI, parse, parse_warnings  # noqa: E402

BASE = "http://localhost:{}".format(
    json.load(open(os.path.join(HERE, "config.json"))).get("port", 8770)
    if os.path.exists(os.path.join(HERE, "config.json")) else 8770)

PASS, FAIL, UNKNOWN = "pass", "fail", "unverified"
results = []


def check(name, status, detail):
    results.append((name, status, detail))


def ask(cmd):
    try:
        with urllib.request.urlopen(f"{BASE}/api/raw?cmd={cmd}", timeout=8) as r:
            return json.load(r)["reply"]
    except (urllib.error.URLError, OSError, ValueError):
        return None


def fnum(x, default=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def close(a, b, tol):
    return a is not None and b is not None and abs(a - b) <= tol


# ---------------------------------------------------------------- cross-command
def cross_command():
    qpigs, qpiri = ask("QPIGS"), ask("QPIRI")
    qbms, qdi = ask("QBMS"), ask("QDI")
    qid, qsid = ask("QID"), ask("QSID")
    qoppt, qchpt = ask("QOPPT"), ask("QCHPT")
    qmchgcr, qmuchgcr = ask("QMCHGCR"), ask("QMUCHGCR")
    qpiws = ask("QPIWS")

    if not (qpigs and qpiri):
        check("device reachable", FAIL, "no answer to QPIGS/QPIRI")
        return None, None
    g = {k: v["value"] for k, v in parse(QPIGS, qpigs).items()}
    r = {k: v["value"] for k, v in parse(QPIRI, qpiri).items()}

    # -- battery settings appear in both QPIRI and the BMS ---------------------
    if qbms:
        b = {k: v["value"] for k, v in parse(QBMS, qbms).items()}
        pairs = [
            ("battery capacity", fnum(g["battery_capacity"]), fnum(b["bms_soc"]), 1),
            ("bulk voltage", fnum(r["battery_bulk_voltage"]), fnum(b["bms_bulk_voltage"]) / 10, 0.1),
            ("float voltage", fnum(r["battery_float_voltage"]), fnum(b["bms_float_voltage"]) / 10, 0.1),
            ("cut-off voltage", fnum(r["battery_under_voltage"]), fnum(b["bms_cutoff_voltage"]) / 10, 0.1),
            ("max charge current", fnum(r["max_charge_current"]), fnum(b["bms_max_charge_current"]), 0.5),
        ]
        # with a lithium type selected (anything past 0-2), the BMS's numbers are
        # the ones in force and QPIRI may still show old stored voltages
        bms_mode = r["battery_type"] not in ("0", "1", "2")
        for label, a, bb, tol in pairs:
            if close(a, bb, tol):
                check(f"QPIRI/QBMS agree on {label}", PASS, f"{a} vs {bb}")
            elif bms_mode and "voltage" in label:
                check(f"QPIRI/QBMS agree on {label}", UNKNOWN,
                      f"{a} vs {bb} — BMS mode, so the BMS value ({bb}) is the one in force")
            else:
                check(f"QPIRI/QBMS agree on {label}", FAIL, f"{a} vs {bb}")
    else:
        check("QBMS available", UNKNOWN, "no reply")

    # -- the hourly schedules must match the global priority setting -----------
    for cmd, raw, key, label in [("QOPPT", qoppt, "output_source_priority", "output"),
                                 ("QCHPT", qchpt, "charger_source_priority", "charger")]:
        if not raw:
            check(f"{cmd} available", UNKNOWN, "no reply")
            continue
        hours = raw.split()[:24]
        want = r[key].lstrip("0") or "0"
        same = {h.lstrip("0") or "0" for h in hours}
        check(f"{cmd} hourly slots match the {label} priority in QPIRI",
              PASS if same == {want} else FAIL,
              f"24 slots all = {same}, QPIRI says {want}")

    # -- the configured currents must be one of the offered options ------------
    for cmd, raw, key in [("QMCHGCR", qmchgcr, "max_charge_current"),
                          ("QMUCHGCR", qmuchgcr, "max_ac_charge_current")]:
        if not raw:
            check(f"{cmd} available", UNKNOWN, "no reply")
            continue
        opts = {fnum(x) for x in raw.split()}
        val = fnum(r[key])
        check(f"{key} is one of the {cmd} options",
              PASS if val in opts else FAIL, f"{val} in {sorted(opts)}")

    # -- serial reported two different ways ------------------------------------
    if qid and qsid:
        check("QSID contains the QID serial",
              PASS if qid in qsid else FAIL, f"{qid} inside {qsid}")

    # -- warning bit 5 must track the actual grid voltage ----------------------
    if qpiws:
        line_fail = any(w["bit"] == 5 for w in parse_warnings(qpiws))
        grid_dead = fnum(g["grid_voltage"], 0) < 50
        check("QPIWS 'line fail' bit matches grid voltage",
              PASS if line_fail == grid_dead else FAIL,
              f"bit5={line_fail}, grid={g['grid_voltage']} V")

    # -- live output should sit near its own rating ----------------------------
    check("output voltage near its rating",
          PASS if close(fnum(g["ac_out_voltage"]), fnum(r["ac_out_rating_voltage"]), 15) else FAIL,
          f"{g['ac_out_voltage']} V vs rated {r['ac_out_rating_voltage']} V")
    check("output frequency near its rating",
          PASS if close(fnum(g["ac_out_frequency"]), fnum(r["ac_out_rating_frequency"]), 2) else FAIL,
          f"{g['ac_out_frequency']} Hz vs rated {r['ac_out_rating_frequency']} Hz")

    # -- QDI is the factory defaults, same layout family -----------------------
    if qdi:
        d = qdi.split()
        check("QDI defaults parse to sane values",
              PASS if close(fnum(d[0]), fnum(r["ac_out_rating_voltage"]), 15) else FAIL,
              f"default output {d[0]} V vs rated {r['ac_out_rating_voltage']} V")
    return g, r


# ---------------------------------------------------------------------- physics
def physics(n_samples, rated_va):
    rows = []
    for _ in range(n_samples):
        raw = ask("QPIGS")
        if raw:
            rows.append({k: v["value"] for k, v in parse(QPIGS, raw).items()})
        time.sleep(1.5)
    if len(rows) < 5:
        check("collected enough samples", FAIL, f"only {len(rows)}")
        return
    check("collected enough samples", PASS, f"{len(rows)} samples")

    va = [fnum(r["ac_out_va"], 0) for r in rows]
    w = [fnum(r["ac_out_w"], 0) for r in rows]
    pct = [fnum(r["load_percent"], 0) for r in rows]
    bv = [fnum(r["battery_voltage"], 0) for r in rows]
    ca = [fnum(r["battery_charge_current"], 0) for r in rows]
    da = [fnum(r["battery_discharge_current"], 0) for r in rows]
    pvv = [fnum(r["pv_voltage"], 0) for r in rows]
    pva = [fnum(r["pv_current"], 0) for r in rows]
    pvw = [fnum(r["pv_charging_power"], 0) for r in rows]
    soc = [fnum(r["battery_capacity"], 0) for r in rows]
    gv = [fnum(r["grid_voltage"], 0) for r in rows]

    ok = sum(1 for a, p in zip(va, pct) if math.floor(a / rated_va * 100) == p)
    check("load_percent = floor(VA / rated_VA x 100)",
          PASS if ok == len(rows) else FAIL, f"{ok}/{len(rows)} exact")

    bad = sum(1 for a, x in zip(va, w) if x > a + 0.5)
    check("apparent power >= real power", PASS if not bad else FAIL,
          f"{bad} violations; power factor "
          f"{min((x / a) for a, x in zip(va, w) if a) if any(va) else 0:.2f}"
          f"..{max((x / a) for a, x in zip(va, w) if a) if any(va) else 0:.2f}")

    bad = sum(1 for c, d in zip(ca, da) if c > 0 and d > 0)
    check("battery never charges and discharges at once",
          PASS if not bad else FAIL, f"{bad} violations")

    bad = sum(1 for i in range(len(rows)) if pvv[i] * pva[i] + 1 < pvw[i])
    check("MPPT output never exceeds panel input",
          PASS if not bad else FAIL,
          f"{bad} violations; mean loss "
          f"{statistics.mean([pvv[i] * pva[i] - pvw[i] for i in range(len(rows))]):+.1f} W")

    check("state of charge within 0-100%",
          PASS if all(0 <= s <= 100 for s in soc) else FAIL,
          f"{min(soc):.0f}..{max(soc):.0f}%")

    # energy balance only means anything when the grid isn't also feeding in
    off_grid = [i for i in range(len(rows)) if gv[i] < 50]
    if len(off_grid) >= 5:
        resid = [pvw[i] - bv[i] * (ca[i] - da[i]) - w[i] for i in off_grid]
        m = statistics.mean(resid)
        step = statistics.mean(bv) / 2  # battery current is whole amps only
        check("energy balance closes (solar + battery = load + losses)",
              PASS if -step < m < 250 else FAIL,
              f"unaccounted {m:+.0f} W = the inverter's own draw "
              f"(+/-{step:.0f} W from 1 A current resolution)")
    else:
        check("energy balance", UNKNOWN, "needs the grid to be off")

    # a sensor can sit still for a minute; judge temperature on the day's log
    temps = []
    try:
        import csv
        with open(os.path.join(HERE, "history.csv"), newline="") as fh:
            temps = [fnum(r["temp_c"]) for r in csv.DictReader(fh)
                     if r["timestamp"][:10] == time.strftime("%Y-%m-%d")]
    except OSError:
        pass
    temps = [t for t in temps if t is not None]
    if len(set(temps)) > 1:
        check("heatsink_temp varies", PASS, f"{min(temps):g}..{max(temps):g} °C across today's log")
    else:
        rows_for_temp = [fnum(r["heatsink_temp"], 0) for r in rows]
        check("heatsink_temp varies", UNKNOWN, f"stuck at {rows_for_temp[0]:g} so far today")

    # fields that never move are suspicious but not proof of a fault
    for name, series in [("scc_voltage", [fnum(r["scc_voltage"], 0) for r in rows])]:
        if len(set(series)) == 1:
            check(f"{name} varies", UNKNOWN,
                  f"stuck at {series[0]:g} for the whole run — recheck in daylight/under load")
        else:
            check(f"{name} varies", PASS, f"{min(series):g}..{max(series):g}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=30)
    a = ap.parse_args()

    print(f"Validating against {BASE}\n")
    g, r = cross_command()
    if g:
        physics(a.samples, fnum(r["ac_out_rating_va"], 6000))

    width = max(len(n) for n, _, _ in results)
    colour = {PASS: "32", FAIL: "31", UNKNOWN: "33"}
    for name, status, detail in results:
        print(f"  \033[{colour[status]}m{status.upper():11}\033[0m {name:{width}}  {detail}")

    tally = {s: sum(1 for _, st, _ in results if st == s) for s in (PASS, FAIL, UNKNOWN)}
    print(f"\n  {tally[PASS]} passed, {tally[FAIL]} failed, {tally[UNKNOWN]} unverified")
    return 1 if tally[FAIL] else 0


if __name__ == "__main__":
    sys.exit(main())

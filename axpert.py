#!/usr/bin/env python3
"""
Read a Voltronic/Axpert inverter (Cypress 0665:5161 USB HID) with no cloud.

  axpert.py                 # full report
  axpert.py --json          # machine readable
  axpert.py --watch 5       # poll live stats every 5s
  axpert.py --raw QPIRI     # send any command
  axpert.py --scan          # probe which commands this unit supports
  axpert.py --bridge http://inverter.local   # read through the ESP32 instead of USB
"""
import argparse, csv, io, json, os, socket, subprocess, sys, time
import http.client, urllib.error, urllib.parse, urllib.request

try:
    import hid
except ImportError:      # not needed when reading through the ESP32 bridge
    hid = None

VID, PID = 0x0665, 0x5161


def crc16(data: bytes) -> bytes:
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    out = []
    for byte in (crc >> 8, crc & 0xFF):
        # these would be misread as control characters
        out.append(byte + 1 if byte in (0x28, 0x0D, 0x0A) else byte)
    return bytes(out)


def verify_reply(raw):
    """Check the reply's own CRC (it covers the leading '('), then strip framing.
    Returns the body text, or None for a NAK or a corrupted reply."""
    frame = raw.split(b"\r")[0]
    if len(frame) < 3:
        return None
    body, crc = frame[:-2], frame[-2:]
    if crc16(body) != crc:
        print(f"axpert: dropped reply with bad CRC: {frame!r}", file=sys.stderr)
        return None
    body = body.lstrip(b"(")
    if body[:3] == b"NAK":
        return None
    return body.decode("ascii", "replace").strip()


class Inverter:
    def __init__(self):
        if hid is None:
            raise RuntimeError("hidapi not installed")
        self.dev = hid.device()
        self.dev.open(VID, PID)
        self.dev.set_nonblocking(0)
        self.report_id = True   # flipped by _probe if the unit dislikes it

    def close(self):
        self.dev.close()

    def _send(self, payload, report_id):
        for i in range(0, len(payload), 8):
            chunk = payload[i:i + 8].ljust(8, b"\x00")
            self.dev.write((b"\x00" + chunk) if report_id else chunk)

    def _read(self, timeout):
        buf, deadline = bytearray(), time.time() + timeout
        while time.time() < deadline:
            chunk = self.dev.read(8, timeout_ms=250)
            if chunk:
                buf.extend(chunk)
                if 0x0D in buf:
                    break
        return bytes(buf)

    def query(self, cmd, timeout=2.0):
        payload = cmd.encode() + crc16(cmd.encode()) + b"\r"
        for report_id in ([self.report_id, not self.report_id]):
            self._send(payload, report_id)
            raw = self._read(timeout)
            if raw:
                self.report_id = report_id
                break
        else:
            return None

        return verify_reply(raw)


def _resolve_local(url):
    """Linux name lookup often misses .local names even when avahi sees them,
    so ask avahi directly. Keeps http://inverter.local working if the IP changes."""
    host = urllib.parse.urlparse(url).hostname or ""
    if not host.endswith(".local"):
        return url
    try:
        socket.gethostbyname(host)
        return url
    except OSError:
        pass
    try:
        out = subprocess.run(["avahi-resolve", "-4", "-n", host], capture_output=True,
                             text=True, timeout=6).stdout.split()
    except (OSError, subprocess.TimeoutExpired):
        return url
    return url.replace(host, out[1], 1) if len(out) == 2 else url


class NetInverter:
    """Same interface as Inverter, but asks the ESP32 bridge over WiFi."""

    def __init__(self, base_url, token=None, http_timeout=6):
        self.base = _resolve_local(base_url.rstrip("/"))
        self.token = token
        self.http_timeout = http_timeout

    def close(self):
        pass

    def _call(self, path, method="GET", body=None, timeout=None):
        req = urllib.request.Request(self.base + path, data=body, method=method)
        if self.token:
            req.add_header("X-Token", self.token)
        for attempt in (1, 2):
            try:
                with urllib.request.urlopen(req, timeout=timeout or self.http_timeout) as r:
                    return r.read()
            except urllib.error.HTTPError as e:   # refusals explain themselves in the body
                return e.read()
            except (urllib.error.URLError, OSError, http.client.HTTPException):
                # one lost packet on a flaky WiFi shouldn't count as a disconnect
                if attempt == 2 or method != "GET":
                    raise

    def query(self, cmd, timeout=2.0):
        d = json.loads(self._call(f"/q?cmd={urllib.parse.quote(cmd)}"))
        if d.get("ok"):
            return verify_reply(bytes.fromhex(d["hex"]))
        if d.get("error") == "no_device":
            # raising makes the dashboard show "not connected" instead of blanks
            raise RuntimeError("bridge is up but the inverter isn't plugged into it")
        return None

    def status(self):
        return json.loads(self._call("/status"))

    def history(self, since=0, limit=2000):
        text = self._call(f"/history?since={since}&limit={limit}", timeout=60).decode()
        return list(csv.DictReader(io.StringIO(text)))

    def set_time(self, unix):
        return json.loads(self._call(f"/time?unix={int(unix)}", "POST"))

    def write(self, cmd):
        """Send a setting change. Returns "ACK", "NAK", or why it didn't happen."""
        d = json.loads(self._call(f"/w?cmd={urllib.parse.quote(cmd)}", "POST"))
        if not d.get("ok"):
            return d.get("error", "failed")
        frame = bytes.fromhex(d["hex"]).split(b"\r")[0]
        if len(frame) < 3 or crc16(frame[:-2]) != frame[-2:]:
            return "reply failed its CRC check — re-read the setting to see if it took"
        return frame[:-2].lstrip(b"(").decode("ascii", "replace")

    def ota(self, path):
        with open(path, "rb") as fh:
            return json.loads(self._call("/ota", "POST", fh.read(), timeout=180))


def open_inverter(bridge_url=None, token=None):
    return NetInverter(bridge_url, token) if bridge_url else Inverter()


# ---- field maps -------------------------------------------------------------

QPIGS = [
    ("grid_voltage", "Grid voltage", "V"), ("grid_frequency", "Grid frequency", "Hz"),
    ("ac_out_voltage", "Output voltage", "V"), ("ac_out_frequency", "Output frequency", "Hz"),
    ("ac_out_va", "Output apparent power", "VA"), ("ac_out_w", "Output active power", "W"),
    ("load_percent", "Output load", "%"), ("bus_voltage", "Bus voltage", "V"),
    ("battery_voltage", "Battery voltage", "V"), ("battery_charge_current", "Battery charging current", "A"),
    ("battery_capacity", "Battery capacity", "%"), ("heatsink_temp", "Heatsink temperature", "C"),
    ("pv_current", "PV input current", "A"), ("pv_voltage", "PV input voltage", "V"),
    ("scc_voltage", "Battery voltage from SCC", "V"), ("battery_discharge_current", "Battery discharge current", "A"),
    ("status_bits", "Device status", ""), ("fan_offset", "Fan battery voltage offset", "10mV"),
    ("eeprom_version", "EEPROM version", ""), ("pv_charging_power", "PV charging power", "W"),
    ("status_bits2", "Device status 2", ""),
    # firmware 60.14 returns 3 more (grid-feed extension)
    ("feed_to_grid", "Solar feed to grid", ""),
    ("country_regulation", "Country regulation", ""),
    ("feed_to_grid_power", "Power fed to grid", "W"),
]

QPIGS2 = [
    ("pv2_current", "PV2 input current", "A"), ("pv2_voltage", "PV2 input voltage", "V"),
    ("pv2_charging_power", "PV2 charging power", "W"),
]

QPIRI = [
    ("grid_rating_voltage", "Grid rating voltage", "V"), ("grid_rating_current", "Grid rating current", "A"),
    ("ac_out_rating_voltage", "AC output rating voltage", "V"), ("ac_out_rating_frequency", "AC output rating frequency", "Hz"),
    ("ac_out_rating_current", "AC output rating current", "A"), ("ac_out_rating_va", "AC output rating apparent power", "VA"),
    ("ac_out_rating_w", "AC output rating active power", "W"), ("battery_rating_voltage", "Battery rating voltage", "V"),
    ("battery_recharge_voltage", "Battery re-charge voltage", "V"), ("battery_under_voltage", "Battery under voltage", "V"),
    ("battery_bulk_voltage", "Battery bulk/absorption voltage", "V"), ("battery_float_voltage", "Battery float voltage", "V"),
    ("battery_type", "Battery type", ""), ("max_ac_charge_current", "Max AC charging current", "A"),
    ("max_charge_current", "Max total charging current", "A"), ("input_voltage_range", "Input voltage range", ""),
    ("output_source_priority", "Output source priority", ""), ("charger_source_priority", "Charger source priority", ""),
    ("parallel_max_num", "Max parallel units", ""), ("machine_type", "Machine type", ""),
    ("topology", "Topology", ""), ("output_mode", "Output mode", ""),
    ("battery_redischarge_voltage", "Battery re-discharge voltage", "V"), ("pv_ok_parallel", "PV OK condition", ""),
    ("pv_power_balance", "PV power balance", ""),
]

ENUMS = {
    # 8 is what a lithium battery with a working BMS link reports (LIb on the screen)
    "battery_type": {"0": "AGM", "1": "Flooded", "2": "User-defined", "3": "Pylontech",
                     "8": "Lithium (BMS link)"},
    "feed_to_grid": {"0": "off", "1": "on"},
    "country_regulation": {"00": "India", "01": "Germany", "02": "South America"},
    "input_voltage_range": {"0": "Appliance", "1": "UPS"},
    "output_source_priority": {"0": "Utility first", "1": "Solar first", "2": "SBU (solar-battery-utility)"},
    "charger_source_priority": {"0": "Utility first", "1": "Solar first", "2": "Solar + utility", "3": "Solar only"},
    "machine_type": {"00": "Grid tie", "01": "Off grid", "10": "Hybrid"},
    "topology": {"0": "Transformerless", "1": "Transformer"},
    "output_mode": {"0": "Single", "1": "Parallel", "2": "Phase L1", "3": "Phase L2", "4": "Phase L3"},
}

MODES = {"P": "Power on", "S": "Standby", "L": "Line / grid", "B": "Battery",
         "F": "Fault", "H": "Power saving", "D": "Shutdown", "Y": "Bypass"}

WARNINGS = {
    1: ("Inverter fault", "fault"), 2: ("Bus over voltage", "fault"), 3: ("Bus under voltage", "fault"),
    4: ("Bus soft start failed", "fault"), 5: ("Line fail", "warn"), 6: ("Output short circuit", "fault"),
    7: ("Inverter voltage too low", "fault"), 8: ("Inverter voltage too high", "fault"),
    9: ("Over temperature", "warn"), 10: ("Fan locked", "warn"), 11: ("Battery voltage high", "warn"),
    12: ("Battery low alarm", "warn"), 14: ("Battery under shutdown", "warn"), 16: ("Overload", "warn"),
    17: ("EEPROM fault", "warn"), 18: ("Inverter over current", "fault"), 19: ("Inverter soft start failed", "fault"),
    20: ("Self test failed", "fault"), 21: ("OP DC voltage over", "fault"), 22: ("Battery open", "fault"),
    23: ("Current sensor failed", "fault"), 24: ("Battery short", "fault"), 25: ("Power limit", "warn"),
    26: ("PV voltage high", "warn"), 27: ("MPPT overload fault", "fault"), 28: ("MPPT overload warning", "warn"),
    29: ("Battery too low to charge", "warn"),
}

FLAGS = {
    "a": "Buzzer", "b": "Overload bypass", "j": "Power saving", "k": "LCD auto-return",
    "u": "Overload restart", "v": "Over-temperature restart", "x": "LCD backlight",
    "y": "Alarm on primary source interrupt", "z": "Fault code record",
    "d": "Flag 'd' (undocumented)",
}


def parse(spec, raw):
    """Map a space-separated reply onto a field spec, keeping anything unmapped."""
    out, vals = {}, raw.split()
    for (key, label, unit), val in zip(spec, vals):
        pretty = ENUMS.get(key, {}).get(val, val)
        out[key] = {"label": label, "value": val, "pretty": pretty, "unit": unit}
    for i, val in enumerate(vals[len(spec):], start=len(spec) + 1):
        out[f"unmapped_{i}"] = {"label": f"Unmapped field {i}", "value": val,
                                "pretty": val, "unit": ""}
    return out


QBMS = [
    ("bms_connect", "BMS connection", ""), ("bms_soc", "Battery state of charge", "%"),
    # order per Voltronic: force-charge, stop-discharge, stop-charge (code 70 = force charge)
    ("bms_force_charge", "BMS force-charge request", ""), ("bms_stop_discharge", "BMS stop-discharge flag", ""),
    ("bms_stop_charge", "BMS stop-charge flag", ""),
    ("bms_bulk_voltage", "BMS bulk voltage", "x0.1V"), ("bms_float_voltage", "BMS float voltage", "x0.1V"),
    ("bms_cutoff_voltage", "BMS cut-off voltage", "x0.1V"),
    ("bms_max_charge_current", "BMS max charge current", "A"),
    ("bms_max_discharge_current", "BMS max discharge current", "A"),
]

QBEQI = [
    ("eq_enabled", "Equalisation enabled", ""), ("eq_time", "Equalisation time", "min"),
    ("eq_period", "Equalisation period", "days"), ("eq_max_current", "Equalisation max current", "A"),
    ("eq_reserved1", "reserved", ""), ("eq_voltage", "Equalisation voltage", "V"),
    ("eq_reserved2", "reserved", ""), ("eq_over_time", "Equalisation timeout", "min"),
    ("eq_active", "Equalisation active now", ""), ("eq_remaining", "Equalisation time remaining", "min"),
]

ENUMS.update({
    "bms_connect": {"0": "connected", "1": "not connected"},
    "eq_enabled": {"0": "no", "1": "yes"},
    "eq_active": {"0": "no", "1": "yes"},
})


# QPIGS field 17, written b7..b0. "confirmed" = I watched the bit change in step
# with a measured value, so the meaning is proven, not just copied from a doc.
STATUS_BITS = [
    ("sbu_priority_version", "SBU priority version added", False),
    ("config_changed", "Settings changed since power-on", False),
    ("scc_firmware_updated", "Solar charger firmware updated", False),
    ("load_on", "Output is switched on", False),
    ("battery_volt_steady", "Battery voltage held steady while charging", False),
    ("charging", "Charging the battery", True),
    ("charging_solar", "Charging from solar", True),
    ("charging_grid", "Charging from the grid", False),
]

# QPIGS field 21, written b10 b11 b12
STATUS2_BITS = [
    ("float_mode", "Charging in float mode", False),
    ("switch_on", "Main switch is on", False),
    ("dustproof", "Dustproof kit installed", False),
]


def parse_status_bits(raw, spec):
    out = []
    for (key, label, confirmed), ch in zip(spec, raw or ""):
        out.append({"key": key, "label": label, "on": ch == "1", "confirmed": confirmed})
    return out


def parse_warnings(raw):
    active = []
    for i, ch in enumerate(raw):
        if ch == "1" and i in WARNINGS:
            name, sev = WARNINGS[i]
            active.append({"bit": i, "name": name, "severity": sev})
    return active


def parse_flags(raw):
    out, state = {}, None
    for ch in raw:
        if ch in "ED":  # uppercase only: lowercase 'd' is the power-saving flag
            state = ch == "E"
        elif ch in FLAGS:
            out[FLAGS[ch]] = state
    return out


# ---- output -----------------------------------------------------------------

def collect(inv):
    d = {}
    for cmd, key in [("QPI", "protocol"), ("QID", "serial"), ("QVFW", "firmware"),
                     ("QVFW2", "firmware2"), ("QMOD", "mode")]:
        r = inv.query(cmd)
        if r:
            d[key] = r
    if d.get("mode"):
        d["mode_text"] = MODES.get(d["mode"].strip(), d["mode"])
    for cmd, key, spec in [("QPIGS", "status", QPIGS), ("QPIGS2", "status2", QPIGS2),
                           ("QPIRI", "rating", QPIRI), ("QBMS", "bms", QBMS),
                           ("QBEQI", "equalisation", QBEQI)]:
        r = inv.query(cmd)
        if r:
            d[key] = parse(spec, r)
    if "status" in d:
        d["status_flags"] = (
            parse_status_bits(d["status"].get("status_bits", {}).get("value"), STATUS_BITS)
            + parse_status_bits(d["status"].get("status_bits2", {}).get("value"), STATUS2_BITS))
    r = inv.query("QPIWS")
    if r:
        d["warnings"] = parse_warnings(r)
    r = inv.query("QFLAG")
    if r:
        d["flags"] = parse_flags(r)
    for cmd, key in [("QET", "energy_total_wh"), ("QLT", "load_total_wh")]:
        r = inv.query(cmd)
        if r:
            d[key] = r
    r = inv.query("QT")
    if r and len(r) == 14:
        d["clock"] = f"{r[0:4]}-{r[4:6]}-{r[6:8]} {r[8:10]}:{r[10:12]}:{r[12:14]}"
        try:
            drift = time.mktime(time.strptime(d["clock"], "%Y-%m-%d %H:%M:%S")) - time.time()
            d["clock_drift_seconds"] = round(drift)
        except ValueError:
            pass
    return d


def report(d):
    def section(title):
        print(f"\n\033[1m{title}\033[0m")

    section("Inverter")
    for k, label in [("serial", "Serial"), ("protocol", "Protocol"),
                     ("firmware", "Firmware"), ("firmware2", "Firmware 2")]:
        if k in d:
            print(f"  {label:32} {d[k]}")
    if "mode_text" in d:
        print(f"  {'Operating mode':32} {d['mode_text']}")

    for key, title in [("status", "Live status"), ("status2", "Second PV tracker")]:
        if key in d:
            section(title)
            for f in d[key].values():
                print(f"  {f['label']:32} {f['pretty']} {f['unit']}".rstrip())

    for key, title in [("rating", "Configuration & ratings"), ("bms", "Battery BMS"),
                       ("equalisation", "Equalisation")]:
        if key in d:
            section(title)
            for f in d[key].values():
                print(f"  {f['label']:32} {f['pretty']} {f['unit']}".rstrip())

    section("Energy counters & clock")
    for k, label in [("energy_total_wh", "Total PV generated (Wh)"), ("load_total_wh", "Total load (Wh)")]:
        if k in d:
            print(f"  {label:32} {d[k]}")
    if "clock" in d:
        print(f"  {'Inverter clock':32} {d['clock']}")
        drift = d.get("clock_drift_seconds")
        if drift is not None and abs(drift) > 120:
            print(f"  \033[33m{'Clock drift vs this PC':32} {drift / 86400:+.1f} days\033[0m")

    if d.get("status_flags"):
        section("What it says it's doing")
        for f in d["status_flags"]:
            mark = "yes" if f["on"] else "no"
            note = "" if f["confirmed"] else "  (from spec, not yet seen change)"
            print(f"  {f['label']:32} {mark}{note}")

    section("Warnings")
    w = d.get("warnings")
    if not w:
        print("  none")
    for item in w or []:
        colour = "31" if item["severity"] == "fault" else "33"
        print(f"  \033[{colour}m{item['severity'].upper():6}\033[0m {item['name']}")

    if d.get("flags"):
        section("Feature flags")
        for name, on in d["flags"].items():
            print(f"  {name:32} {'on' if on else 'off'}")


WATCH_COLS = ["ac_out_w", "load_percent", "battery_voltage", "battery_capacity",
              "pv_voltage", "pv_charging_power", "grid_voltage", "heatsink_temp"]


def watch(inv, interval, csv_path=None):
    csv_file = None
    if csv_path:
        new = not os.path.exists(csv_path)
        csv_file = open(csv_path, "a", buffering=1)
        if new:
            csv_file.write(",".join(["timestamp", "mode"] + WATCH_COLS) + "\n")

    print("  ".join(f"{h:>10}" for h in ["time", "mode"] + WATCH_COLS))
    try:
        while True:
            mode = (inv.query("QMOD") or "?").strip()
            raw = inv.query("QPIGS")
            if raw:
                s = parse(QPIGS, raw)
                vals = [s.get(c, {}).get("value", "") for c in WATCH_COLS]
                mode_text = MODES.get(mode, mode)
                print("  ".join(f"{v:>10}" for v in
                                [time.strftime("%H:%M:%S"), mode_text[:10]] + vals), flush=True)
                if csv_file:
                    csv_file.write(",".join([time.strftime("%Y-%m-%dT%H:%M:%S"), mode_text] + vals) + "\n")
            time.sleep(interval)
    finally:
        if csv_file:
            csv_file.close()


def scan(inv):
    cmds = ["QPI", "QID", "QSID", "QVFW", "QVFW2", "QMOD", "QPIGS", "QPIGS2", "QPIRI",
            "QPIWS", "QFLAG", "QDI", "QMCHGCR", "QMUCHGCR", "QOPPT", "QCHPT", "QBEQI",
            "QET", "QLT", "QLD", "QOPM", "QBMS", "QT", "QBOOT", "QPGS0", "QPGS1"]
    for c in cmds:
        r = inv.query(c, timeout=1.2)
        print(f"  {c:10} {'-- no response' if r is None else r}")


def load_config():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


SETTING_NAMES = {
    "POP00": "output priority → utility first",
    "POP01": "output priority → solar first",
    "POP02": "output priority → SBU (solar, then battery, then grid)",
    "PCP00": "charger → utility first",
    "PCP01": "charger → solar first",
    "PCP02": "charger → solar + utility",
    "PCP03": "charger → solar only",
}


def change_setting(inv, cmd):
    what = SETTING_NAMES.get(cmd) or ("set the clock" if cmd.startswith("DAT") else cmd)
    before = inv.query("QT" if cmd.startswith("DAT") else "QPIRI")
    answer = input(f"Send {cmd} ({what}) to the inverter? Type yes to send: ")
    if answer.strip().lower() != "yes":
        print("Nothing sent.")
        return
    print(f"Inverter replied: {inv.write(cmd)}")
    if cmd.startswith("DAT"):
        print(f"  clock: {before} → {inv.query('QT')}")
        return
    after = inv.query("QPIRI")
    if before and after:
        b, a = parse(QPIRI, before), parse(QPIRI, after)
        changed = [k for k in a if k in b and a[k]["value"] != b[k]["value"]]
        for k in changed:
            print(f"  {a[k]['label']}: {b[k]['pretty']} → {a[k]['pretty']}")
        if not changed:
            print("  no setting changed on read-back")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--watch", type=float, metavar="SECONDS")
    ap.add_argument("--csv", metavar="FILE", help="append --watch samples to a CSV")
    ap.add_argument("--raw", nargs="+", metavar="CMD")
    ap.add_argument("--scan", action="store_true")
    ap.add_argument("--bridge", metavar="URL", help="read through the ESP32, e.g. http://inverter.local")
    ap.add_argument("--token", help="bridge token (default: bridge_token from config.json)")
    ap.add_argument("--set", metavar="CMD", help="change a setting via the bridge, e.g. POP02 (asks first)")
    ap.add_argument("--set-clock", action="store_true", help="set the inverter clock to this computer's time")
    ap.add_argument("--ota", metavar="FIRMWARE_BIN", help="update the ESP32 firmware over WiFi")
    a = ap.parse_args()
    if (a.set or a.set_clock or a.ota) and not a.bridge:
        sys.exit("--set, --set-clock and --ota go through the ESP32: add --bridge URL")

    try:
        inv = open_inverter(a.bridge, a.token or load_config().get("bridge_token"))
    except OSError as e:
        sys.exit(f"Cannot open the inverter: {e}\n"
                 "Either run with sudo, or install the udev rule (see README).")
    try:
        if a.set or a.set_clock:
            change_setting(inv, a.set or "DAT" + time.strftime("%y%m%d%H%M%S"))
        elif a.ota:
            print(inv.ota(a.ota))
        elif a.raw:
            for c in a.raw:
                print(f"{c}: {inv.query(c)}")
        elif a.scan:
            scan(inv)
        elif a.watch:
            watch(inv, a.watch, a.csv)
        else:
            d = collect(inv)
            print(json.dumps(d, indent=2)) if a.json else report(d)
    except KeyboardInterrupt:
        pass
    finally:
        inv.close()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Telegram alerts for the home power dashboard. Reads the dashboard's own API
on this machine, so it never touches the inverter itself.

Needs telegram_token (the bot token, one line) next to this file and
"telegram_chat_id" in config.json."""
import json, os, statistics, time, urllib.request
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
API = "http://127.0.0.1:8770"
STATE_PATH = os.path.join(HERE, "notify_state.json")
TOKEN = open(os.path.join(HERE, "telegram_token")).read().strip()
CHAT = json.load(open(os.path.join(HERE, "config.json")))["telegram_chat_id"]

GRID_SETTLE_S = 60          # ignore flickers shorter than this
LOW_SOC, CRITICAL_SOC, REARM_SOC = 25, 15, 35
OFFLINE_AFTER_S = 600
SUMMARY_HOUR = 22
BMS_FLAGS = {
    "bms_force_charge": "BMS asks for a full charge (code 70)",
    "bms_stop_charge": "BMS won't accept charging (code 69)",
    "bms_stop_discharge": "BMS stopped the battery powering the house (code 71)",
}


def send(text):
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                                 data=json.dumps({"chat_id": CHAT, "text": text}).encode(),
                                 headers={"Content-Type": "application/json"})
    for attempt in range(5):
        try:
            urllib.request.urlopen(req, timeout=30).read()
            return
        except Exception as e:
            print(f"telegram send failed ({e}), retrying", flush=True)
            time.sleep(10 * (attempt + 1))


def get(path):
    with urllib.request.urlopen(API + path, timeout=60) as r:
        return json.load(r)


def clock(d):
    return d.strftime("%-I:%M %p")


def dur(minutes):
    minutes = int(round(minutes))
    h, m = divmod(minutes, 60)
    return f"{m} min" if not h else f"{h} h" + (f" {m} min" if m else "")


def forecast(cuts, off, since, now):
    """When the current stretch probably ends, from stretches of the same kind
    that began near the same time of day in the last 7 days (the schedule
    repeats daily and each slot has its own length). Mirrors the dashboard."""
    parse = datetime.fromisoformat
    week = now - timedelta(days=7)
    done = [c for c in cuts if not c["ongoing"]]
    if off:
        past = [(parse(c["start"]), c["min"]) for c in done if parse(c["start"]) > week]
    else:
        recent = [c for c in cuts if parse(c["end"]) > week]
        past = [(parse(a["end"]), (parse(b["start"]) - parse(a["end"])).total_seconds() / 60)
                for a, b in zip(recent, recent[1:])]
        past = [p for p in past if p[1] > 0]
    tod = lambda d: d.hour * 60 + d.minute
    near = [p for p in past if min(abs(tod(p[0]) - tod(since)), 1440 - abs(tod(p[0]) - tod(since))) <= 90]
    mins = sorted(m for _, m in (near if len(near) >= 2 else past))
    if len(mins) < 2:
        return None
    q = lambda p: mins[min(len(mins) - 1, int(p * len(mins)))]
    at = lambda m: since + timedelta(minutes=m)
    return at(statistics.median(mins)), at(q(0.25)), at(q(0.75))


def battery_line(s, hours_needed=None):
    soc = round(s["battery_soc"])
    kwh, house = (s.get("config") or {}).get("battery_kwh"), s.get("typical_load_w")
    line = f"🔋 Battery {soc}%"
    if s.get("blackout_hours") and not s["grid_on"]:
        line += f" · lasts ~{dur(s['blackout_hours'] * 60)} at your usual {house} W"
    if hours_needed and kwh and house:
        line += f"\n   ~{max(0, round(soc - house * hours_needed / (kwh * 10)))}% when the grid's back"
    return line


class Notifier:
    def __init__(self):
        try:
            self.st = json.load(open(STATE_PATH))
        except (OSError, ValueError):
            self.st = {}
        self.grid = None            # settled grid state
        self.pending = None         # (state, first seen)
        self.changed_at = None
        self.down_since = None

    def save(self):
        with open(STATE_PATH, "w") as fh:
            json.dump(self.st, fh)

    def tick(self):
        try:
            s = get("/api/state")
        except Exception:
            s = {"connected": False}
        now = datetime.now()

        # the dashboard can't reach the ESP32 / inverter
        if not s.get("connected"):
            self.down_since = self.down_since or now
            if (now - self.down_since).total_seconds() > OFFLINE_AFTER_S and not self.st.get("down"):
                self.st["down"] = True
                send(f"📴 Lost contact with the inverter since {clock(self.down_since)}\n"
                     "The ESP32 may be unplugged or off WiFi.")
            return
        if self.st.pop("down", None):
            send(f"✅ Inverter readings are back (lost since {clock(self.down_since)})")
        self.down_since = None

        self.check_grid(s, now)
        self.check_battery(s)
        self.check_flags(s)
        self.check_summary(s, now)
        self.save()

    def check_grid(self, s, now):
        g = bool(s["grid_on"])
        if self.grid is None:                      # first reading: learn, don't announce
            self.grid, self.changed_at = g, now
            try:
                cur = get("/api/outages?days=2")["current"]
                if cur and cur["state"] == ("on" if g else "off"):
                    self.changed_at = datetime.fromisoformat(cur["since"])
            except Exception:
                pass
            return
        if g == self.grid:
            self.pending = None
            return
        if not self.pending or self.pending[0] != g:
            self.pending = (g, now)
            return
        if (now - self.pending[1]).total_seconds() < GRID_SETTLE_S:
            return
        was, since = self.changed_at, self.pending[1]
        self.grid, self.changed_at, self.pending = g, since, None
        try:
            f = forecast(get("/api/outages?days=8")["cuts"], not g, since, now)
        except Exception:
            f = None
        if not g:
            msg = f"🔴 Grid OFF at {clock(since)}"
            if f:
                msg += f"\n⏱ Back ~{clock(f[0])} (usually {clock(f[1])}–{clock(f[2])})"
            msg += "\n" + battery_line(s, (f[0] - now).total_seconds() / 3600 if f else None)
        else:
            msg = f"🟢 Grid back at {clock(since)}"
            if was:
                msg += f" · was off {dur((since - was).total_seconds() / 60)}"
            if f:
                msg += f"\n⏱ Next cut ~{clock(f[0])} (usually {clock(f[1])}–{clock(f[2])})"
            msg += f"\n🔋 Battery {round(s['battery_soc'])}%"
        send(msg)

    def check_battery(self, s):
        soc = s["battery_soc"]
        if soc >= REARM_SOC:
            self.st.pop("low", None)
        if s["battery_direction"] != "discharging":
            return
        level = "critical" if soc <= CRITICAL_SOC else "low" if soc <= LOW_SOC else None
        if level and self.st.get("low") != "critical" and self.st.get("low") != level:
            self.st["low"] = level
            send(("🪫 Battery critical" if level == "critical" else "🔋 Battery low")
                 + f": {round(soc)}% and dropping · using {s['load_w']:.0f} W now"
                 + ("\nTurn off heavy loads." if level == "critical" else ""))

    def check_flags(self, s):
        warn = sorted({w["name"] for w in s.get("warnings", [])} - {"Line fail"})
        bms = (s.get("slow") or {}).get("bms") or {}
        flags = sorted(k for k in BMS_FLAGS if (bms.get(k) or {}).get("value") == "1")
        old_w, old_f = self.st.get("warnings"), self.st.get("bms")
        if old_w is not None:
            for w in set(warn) - set(old_w):
                send(f"⚠️ Inverter warning: {w}")
            for w in set(old_w) - set(warn):
                send(f"✅ Warning cleared: {w}")
        if old_f is not None:
            for k in set(flags) - set(old_f):
                send(f"⚠️ {BMS_FLAGS[k]}")
            for k in set(old_f) - set(flags):
                send(f"✅ Cleared: {BMS_FLAGS[k]}")
        self.st["warnings"], self.st["bms"] = warn, flags

    def check_summary(self, s, now):
        today = now.strftime("%Y-%m-%d")
        if now.hour < SUMMARY_HOUR or self.st.get("summary") == today:
            return
        self.st["summary"] = today
        e = s.get("energy_today") or {}
        try:
            out = get("/api/outages?days=1")
            day = next((d for d in out["per_day"] if d["date"] == today), {})
            cuts, off_h = day.get("cuts", 0), day.get("off_h", 0)
        except Exception:
            cuts, off_h = "?", 0
        send(f"🌙 Today\n☀️ Solar {e.get('solar_wh', 0) / 1000:.1f} kWh · 🏠 House {e.get('load_wh', 0) / 1000:.1f} kWh\n"
             f"⚡ Grid off {off_h:.1f} h · {cuts} cuts\n🔋 Battery {round(s['battery_soc'])}% now")


if __name__ == "__main__":
    n = Notifier()
    print("notifier running", flush=True)
    while True:
        try:
            n.tick()
        except Exception as e:
            print(f"notifier error: {e}", flush=True)
        time.sleep(15)

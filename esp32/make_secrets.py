#!/usr/bin/env python3
"""Create the two secret headers the firmware needs, and put the matching token
in config.json so the dashboard can use it. Nothing here is ever committed."""
import getpass, json, os, secrets, sys

HERE = os.path.dirname(os.path.abspath(__file__))
WIFI = os.path.join(HERE, "src", "wifi_secrets.h")
TOKEN = os.path.join(HERE, "src", "bridge_secrets.h")
CONFIG = os.path.join(HERE, "..", "config.json")
EXAMPLE = os.path.join(HERE, "..", "config.example.json")


def c_string(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


if "--force" not in sys.argv and (os.path.exists(WIFI) or os.path.exists(TOKEN)):
    sys.exit("Secret files already exist. Run with --force to replace them.")

ssid = input("WiFi name (2.4 GHz network): ").strip()
password = getpass.getpass("WiFi password: ")
token = secrets.token_hex(16)

with open(WIFI, "w") as fh:
    fh.write(f"#define WIFI_SSID {c_string(ssid)}\n#define WIFI_PASS {c_string(password)}\n")
with open(TOKEN, "w") as fh:
    fh.write(f"#define BRIDGE_TOKEN {c_string(token)}\n")

path = CONFIG if os.path.exists(CONFIG) else EXAMPLE
config = json.load(open(path))
config["bridge_token"] = token
config.setdefault("bridge_url", None)
config["bridge_url"] = config["bridge_url"] or "http://inverter.local"
with open(CONFIG, "w") as fh:
    json.dump(config, fh, indent=2)
    fh.write("\n")

print("Wrote src/wifi_secrets.h, src/bridge_secrets.h, and the token into config.json.")

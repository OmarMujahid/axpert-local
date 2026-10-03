# ESP32-S3 WiFi bridge

An ESP32-S3 sits next to the inverter, plugs into the inverter's **USB port** (acting as USB host), and serves readings over WiFi. It also records a reading every 10 seconds into its own flash, so nothing is lost while your computer is off.

```
inverter USB ──▶ OTG adapter ──▶ ESP32-S3 "USB" port        "COM" port ◀── phone charger
                                       │
                                       └── WiFi ──▶ dashboard on your laptop / Pi
```

The firmware only moves bytes. All parsing stays in `axpert.py`, so fixing a field mapping never needs a reflash.

## Parts

| Part | Notes |
|---|---|
| **ESP32-S3 board with two USB-C ports** labelled **USB** and **COM** (e.g. "ESP32-S3 N16R8") | Must be an **S3** — the classic ESP32 can't be a USB host. `partitions.csv` assumes **16 MB flash**; on an 8 MB board, shrink the `history` partition |
| **USB-C OTG adapter** (USB-C male → USB-A female) | Goes in the board's **USB** port; the inverter's normal cable plugs into it |
| **USB-A → USB-C cable** | For the **COM** port. See the gotcha below |
| **5 V phone charger** | Powers the board permanently through **COM**. Plug it into a socket the inverter powers, so it survives blackouts |

> **Cable gotcha:** many of these boards lack the resistors a USB-C laptop port needs before it supplies power on **COM**. With a **C-to-C** cable the board stays completely dark. Use an **A-to-C** cable. Charge-only cables are the other common reason a board "isn't detected".

## 1. Toolchain

```bash
./venv/bin/pip install platformio
sudo usermod -aG dialout $USER     # serial port access; then log out and back in
```

The first build downloads ~6 GB of compilers into `~/.platformio`.

## 2. Secrets

```bash
cd esp32
../venv/bin/python make_secrets.py
```

It asks for your WiFi name and password (**2.4 GHz only** — the ESP32 has no 5 GHz radio) and writes:

- `src/wifi_secrets.h`
- `src/bridge_secrets.h` — a random token that guards setting changes and updates
- the same token into `../config.json` as `bridge_token`, plus `bridge_url: http://inverter.local`

None of these files are committed (see `.gitignore`).

## 3. First flash (cable, once)

Plug the board's **COM** port into your computer:

```bash
cd esp32
../venv/bin/pio run -t erase       # first time only
../venv/bin/pio run -t upload
../venv/bin/pio device monitor     # watch it boot; Ctrl-C to leave
```

You should see `online at http://192.168.x.x  (also http://inverter.local)`.

**Note:** opening the COM serial port resets the board. That's normal and only happens while it's on your computer.

## 4. Connect it to the inverter

1. Inverter USB cable → OTG adapter → board's **USB** port
2. Board's **COM** port → phone charger
3. Within a few seconds the log (or `http://inverter.local/status`) shows `usb_connected: true`

Then point the dashboard at it in `config.json`:

```json
"bridge_url": "http://inverter.local"
```

If `.local` names don't resolve on your machine, use the IP instead, and ideally reserve that IP for the board in your router.

## API

| Endpoint | Token | Does |
|---|---|---|
| `GET /q?cmd=QPIGS` | — | Any `Q…` query; raw reply as hex (`axpert.py` checks its CRC) |
| `GET /status` | — | Firmware version, USB state, WiFi signal and last WiFi error, clock, history counters |
| `GET /history?since=N&limit=500` | — | Readings the board recorded itself, as CSV |
| `POST /w?cmd=POP02` | ✅ | A setting change: only `POP00-02`, `PCP00-03`, `DATyymmddhhmmss` are accepted |
| `POST /time?unix=…` | ✅ | Lend it the time if it has no internet for NTP |
| `POST /ota` | ✅ | New firmware over WiFi |

The token goes in an `X-Token` header. `axpert.py` and the dashboard handle it for you.

## Changing settings from your computer

```bash
./venv/bin/python axpert.py --bridge http://inverter.local --set POP02   # asks, sends, reads back
./venv/bin/python axpert.py --bridge http://inverter.local --set-clock   # inverter clock = this computer
```

## Wireless updates

```bash
cd esp32 && ../venv/bin/pio run && cd ..
./venv/bin/python axpert.py --bridge http://inverter.local --ota esp32/.pio/build/esp32s3/firmware.bin
```

A new firmware boots **on probation**. It's kept only after it has run for 30 s with WiFi up. If it never gets online, the board reboots after 5 minutes and the bootloader goes back to the previous version. Recorded history survives updates.

## History on the board

- One 32-byte record every 10 s in a ring buffer over the `history` partition: ~389,000 records ≈ 45 days on 16 MB flash.
- Each record's sequence number is written last, so a power cut mid-write never leaves a half-record that looks valid.
- The dashboard pulls everything it missed when it (re)connects and writes it into `history.csv` and `events.csv`, deduplicated by time.
- Records taken before the board learned the time are dated from later records in the same boot.

## WiFi error codes

`/status` → `last_wifi_error`, and the serial log, give the ESP-IDF reason:

| Code | Meaning |
|---|---|
| 0 | No error since boot |
| 2 / 4 | Authentication / association timed out — weak signal or busy router |
| 15 / 204 | Handshake failed — usually the wrong password |
| 201 | Network not found — wrong name, or it's 5 GHz only |

Signal (`wifi_rssi`) better than about −75 dBm is fine; below −80 readings start dropping.

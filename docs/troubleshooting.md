# Troubleshooting

## USB

| Symptom | Cause / fix |
|---|---|
| No `/dev/ttyUSB0` | Normal. It's a HID device: look for `0665:5161` in `lsusb` and a `/dev/hidrawN` |
| `open failed` / permission denied | Run `./linux/install.sh` (udev rule), make sure you're in `plugdev`, then replug the cable |
| `open failed` while the dashboard runs | Only one program can hold the USB port. Stop the dashboard, or query through it: `http://localhost:8770/api/raw?cmd=QPIGS` |
| Every query times out | Try `axpert.py --raw QPI`. If silent, check the cable; some units need a replug after the udev rule |

## ESP32 board

| Symptom | Cause / fix |
|---|---|
| Not detected at all (`lsusb` shows nothing new) | Charge-only cable, or a USB-C → USB-C cable on a board without CC resistors. Use an **A-to-C** data cable on the **COM** port |
| LED off on COM | Same as above — the laptop isn't supplying power |
| `/dev/ttyACM0` exists but permission denied | `sudo usermod -aG dialout $USER`, then log out and in |
| Board reboots when you open the serial monitor | Normal: opening the port toggles its reset lines |
| `usb_connected: false` | Inverter cable must go through the OTG adapter into the **USB** port, not COM |

## Can't reach the ESP32 from your computer

| Check | |
|---|---|
| Is it online? | Serial log shows `online at http://…`, or check your router's client list |
| Can another device reach it? | Open `http://<ip>/status` on a phone on the same WiFi with its VPN off |
| Phone works, computer doesn't | A VPN **kill switch** may block local traffic — allow LAN access in your VPN settings |
| Nothing reaches it | Router **client isolation** (guest networks often have it). On OpenWrt: Network → Wireless → your network → Advanced → untick *Isolate Clients* |
| `inverter.local` doesn't resolve | Some Linux setups only resolve `.local` through avahi. `axpert.py` falls back to `avahi-resolve`; otherwise use the IP |
| Flaky, slow replies | Weak signal: check `wifi_rssi` in `/status`. Below about −80 dBm, move the board or the router |

## Readings look wrong

Run `./venv/bin/python validate.py` while the dashboard is running. Failures point at the field that doesn't behave as expected. Open an issue with the output and `axpert.py --scan`.

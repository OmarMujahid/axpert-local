#!/usr/bin/env bash
# Sets up the laptop/Pi side: Python environment, USB permission, optional autostart.
set -euo pipefail
cd "$(dirname "$0")/.."
REPO="$(pwd)"

ask() { read -r -p "$1 [y/N] " a; [[ $a == [yY]* ]]; }

echo "== 1/3  Python environment"
python3 -m venv venv
./venv/bin/pip install -q --upgrade pip
./venv/bin/pip install -q -r requirements.txt
[ -f config.json ] || cp config.example.json config.json

echo "== 2/3  USB access"
if ask "Install the udev rule so the inverter's USB port works without sudo? (needs your password; skip if you'll only use the ESP32 bridge)"; then
    sudo install -m 644 linux/99-axpert.rules /etc/udev/rules.d/99-axpert.rules
    sudo udevadm control --reload
    sudo udevadm trigger --subsystem-match=hidraw --subsystem-match=usb
    id -nG | grep -qw plugdev || echo "   Note: you're not in the plugdev group — run: sudo usermod -aG plugdev \$USER, then log out and in"
    echo "   Unplug and replug the inverter's USB cable."
fi

echo "== 3/3  Autostart"
if ask "Start the dashboard automatically when you log in?"; then
    mkdir -p ~/.config/systemd/user
    sed "s#@REPO@#$REPO#g" linux/inverter-dashboard.service > ~/.config/systemd/user/inverter-dashboard.service
    systemctl --user daemon-reload
    systemctl --user enable --now inverter-dashboard
    echo "   Running. Stop it any time with: systemctl --user disable --now inverter-dashboard"
else
    echo "   Start it yourself with: ./venv/bin/python dashboard.py"
fi

echo
echo "Done. Open http://localhost:8770"

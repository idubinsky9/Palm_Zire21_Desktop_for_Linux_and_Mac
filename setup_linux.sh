#!/usr/bin/env bash
# Debian 13 setup for Palm Desk. Run as your normal user: bash setup.sh
set -euo pipefail
sudo apt update
sudo apt install -y git nodejs npm python3 python3-tk build-essential libudev-dev usbutils
DIR="$HOME/.local/share/palm-sync"
[ -d "$DIR" ] || git clone https://github.com/jichu4n/palm-sync.git "$DIR"
cd "$DIR"
git checkout -q f4da46b8fc400c611fddba2cb4be5c236d03e2f2
npm install
npm run build:tsc
# USB permissions, and keep the old 'visor' kernel driver from grabbing the Palm
sudo cp 60-palm-os-devices.rules /etc/udev/rules.d/
echo "blacklist visor" | sudo tee /etc/modprobe.d/blacklist-visor.conf >/dev/null
sudo modprobe -r visor 2>/dev/null || true
sudo udevadm control --reload-rules
echo "Done. Re-plug the cable, then run: python3 palm_desk.py"

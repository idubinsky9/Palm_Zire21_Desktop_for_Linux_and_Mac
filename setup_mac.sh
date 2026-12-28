#!/bin/bash
# macOS (Apple Silicon) setup for Palm Desk. Run as your normal user: bash setup_mac.sh
set -euo pipefail
APPDIR="$(cd "$(dirname "$0")" && pwd)"
if [ ! -f "$APPDIR/palm_desk_mac.py" ]; then
  echo "Put palm_desk_mac.py in the same folder as this script."; exit 1
fi
BREW="$(command -v brew || echo /opt/homebrew/bin/brew)"
if [ ! -x "$BREW" ]; then
  echo "Homebrew is missing. Install it from https://brew.sh and run this script again."; exit 1
fi
"$BREW" install git node@24 python@3.13 python-tk@3.13
NODEBIN="$("$BREW" --prefix node@24)/bin"
export PATH="$NODEBIN:$PATH"
PY="$("$BREW" --prefix python@3.13)/bin/python3.13"
DIR="$HOME/.local/share/palm-sync"
[ -d "$DIR" ] || git clone https://github.com/jichu4n/palm-sync.git "$DIR"
cd "$DIR"
git checkout -q f4da46b8fc400c611fddba2cb4be5c236d03e2f2
npm install
npm run build:tsc
echo "$NODEBIN/node" > "$DIR/node-path"
# double-clickable launcher on the Desktop
LAUNCH="$HOME/Desktop/Palm Desk.command"
printf '#!/bin/bash\nexec "%s" "%s"\n' "$PY" "$APPDIR/palm_desk_mac.py" > "$LAUNCH"
chmod +x "$LAUNCH"
echo "Done. Double-click 'Palm Desk.command' on the Desktop."

#!/usr/bin/env bash
# Adds Campaign Vault to your applications menu. Undo: ./install-launcher.sh --remove
set -euo pipefail
here="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
apps="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
file="$apps/campaign-vault.desktop"
if [ "${1:-}" = "--remove" ]; then rm -f "$file"; echo "Removed."; exit 0; fi
case "$here" in *[\"\`\$\\%]*) echo "Move this folder to a path without quotes, \$, %, \` or \\ and try again." >&2; exit 1;; esac
mkdir -p "$apps"
cat > "$file" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Campaign Vault
Comment=Campaign manager and PDF reference library
Exec="$here/campaign-tools"
Terminal=true
Categories=Game;Office;
DESKTOP
echo "Done. Look for Campaign Vault in your applications menu."

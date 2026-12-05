#!/usr/bin/env bash
# Remove Aether. Your settings (~/.config/aether) and search index are kept unless you pass --purge.
set -euo pipefail
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
systemctl --user disable --now aether-indexer.service >/dev/null 2>&1 || true
rm -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/aether-indexer.service"
systemctl --user daemon-reload >/dev/null 2>&1 || true
rm -f "$HOME/.local/bin/aether" "$DATA/applications/aether.desktop"
find "$DATA/icons/hicolor" -name 'aether.png' -o -name 'aether.svg' 2>/dev/null | xargs -r rm -f
rm -rf "$DATA/aether/versions" "$DATA/aether/current" "$DATA/aether/previous" "$DATA/aether/venv"
if [[ "${1:-}" == "--purge" ]]; then
    rm -rf "$DATA/aether" "${XDG_CONFIG_HOME:-$HOME/.config}/aether" "${XDG_STATE_HOME:-$HOME/.local/state}/aether"
    echo "Aether and all its data were removed."
else
    echo "Aether was removed. Settings and the search index were kept (use --purge to delete them)."
fi

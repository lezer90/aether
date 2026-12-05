#!/usr/bin/env bash
# Aether installer: per-user, no root needed except for the optional pacman step.
#
#   ./scripts/install.sh            install / reinstall from this folder
#   ./scripts/install.sh --no-deps  skip the pacman dependency step
#
# Layout (this is what the in-app updater expects):
#   ~/.local/share/aether/versions/<version>/   the program
#   ~/.local/share/aether/current -> versions/<version>
#   ~/.local/share/aether/venv/                 Python environment (uses system PyQt6)
#   ~/.local/bin/aether                         launcher
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
HOME_DIR="$DATA/aether"
BIN="$HOME/.local/bin"
VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$SRC/aether/__init__.py")"

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
info() { printf '  \033[36m•\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }

bold "Installing Aether $VERSION"

# ---------------------------------------------------------------- system packages
if [[ "${1:-}" != "--no-deps" ]] && command -v pacman >/dev/null 2>&1; then
    PKGS=(python python-pyqt6 udisks2 polkit ntfs-3g exfatprogs dosfstools wl-clipboard
          ffmpegthumbnailer poppler libarchive xdg-utils)
    MISSING=()
    for p in "${PKGS[@]}"; do pacman -Qi "$p" >/dev/null 2>&1 || MISSING+=("$p"); done
    if ! pacman -Qi papirus-icon-theme >/dev/null 2>&1 && ! pacman -Qi breeze-icons >/dev/null 2>&1; then
        MISSING+=(papirus-icon-theme)
    fi
    if ((${#MISSING[@]})); then
        info "Installing system packages: ${MISSING[*]}"
        sudo pacman -S --needed "${MISSING[@]}"
    else
        info "System packages already installed"
    fi
    command -v ollama >/dev/null 2>&1 || warn "Ollama not found: content search will use keyword matching. Install it with: sudo pacman -S ollama (or ollama-cuda / ollama-rocm for GPUs)"
fi

# ---------------------------------------------------------------- program files
TARGET="$HOME_DIR/versions/$VERSION"
info "Copying program to $TARGET"
mkdir -p "$HOME_DIR/versions"
rm -rf "$TARGET.tmp"
mkdir -p "$TARGET.tmp"
( cd "$SRC" && tar --exclude=.git --exclude=__pycache__ --exclude=.venv --exclude=venv -cf - . ) | tar -xf - -C "$TARGET.tmp"
echo managed > "$TARGET.tmp/.aether-install"
rm -rf "$TARGET"
mv "$TARGET.tmp" "$TARGET"
if [[ -L "$HOME_DIR/current" ]]; then
    PREV="$(readlink -f "$HOME_DIR/current")"
    [[ "$PREV" != "$TARGET" ]] && echo "$PREV" > "$HOME_DIR/previous"
fi
ln -sfn "versions/$VERSION" "$HOME_DIR/current"

# ---------------------------------------------------------------- python environment
if [[ ! -x "$HOME_DIR/venv/bin/python" ]]; then
    info "Creating Python environment"
    python3 -m venv --system-site-packages "$HOME_DIR/venv"
fi
info "Installing Python packages (chromadb, watchdog, pypdf, pygments)"
"$HOME_DIR/venv/bin/pip" install --quiet --upgrade pip >/dev/null 2>&1 || true
"$HOME_DIR/venv/bin/pip" install --quiet -r "$TARGET/requirements.txt"
if ! "$HOME_DIR/venv/bin/python" -c "import PyQt6.QtWidgets" 2>/dev/null; then
    info "PyQt6 not found system-wide, installing it into the environment"
    "$HOME_DIR/venv/bin/pip" install --quiet PyQt6
fi

# ---------------------------------------------------------------- launcher, menu entry, icons
mkdir -p "$BIN"
cat > "$BIN/aether" <<LAUNCH
#!/usr/bin/env bash
exec "$HOME_DIR/venv/bin/python" "$HOME_DIR/current/main.py" "\$@"
LAUNCH
chmod +x "$BIN/aether"

mkdir -p "$DATA/applications"
sed "s|^Exec=aether|Exec=$BIN/aether|; s|^TryExec=aether|TryExec=$BIN/aether|" "$TARGET/aether.desktop" \
    > "$DATA/applications/aether.desktop"
for s in 16 24 32 48 64 128 256 512; do
    install -Dm644 "$TARGET/assets/icons/aether-$s.png" "$DATA/icons/hicolor/${s}x${s}/apps/aether.png"
done
install -Dm644 "$TARGET/assets/aether.svg" "$DATA/icons/hicolor/scalable/apps/aether.svg"
command -v update-desktop-database >/dev/null && update-desktop-database -q "$DATA/applications" || true
command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -q -t "$DATA/icons/hicolor" 2>/dev/null || true

# keep the background service (if enabled) on the new launcher
if systemctl --user is-enabled aether-indexer.service >/dev/null 2>&1; then
    "$BIN/aether" --install-service >/dev/null && info "Restarted the background indexer"
fi

case ":$PATH:" in *":$BIN:"*) ;; *) warn "$BIN is not in your PATH; add it to your shell profile to run 'aether' from a terminal";; esac

bold "Done. Start Aether from your app launcher or run: aether"
echo "  Optional: make it your default file manager:  xdg-mime default aether.desktop inode/directory"
echo "  Optional: content search needs Ollama:          ollama pull nomic-embed-text"

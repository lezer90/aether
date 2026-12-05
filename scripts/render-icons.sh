#!/usr/bin/env bash
# Re-render assets/icons/aether-*.png from assets/aether.svg (transparent background).
# Needs rsvg-convert (pacman -S librsvg) or ImageMagick (pacman -S imagemagick).
set -euo pipefail
cd "$(dirname "$0")/.."
svg=assets/aether.svg
mkdir -p assets/icons
for size in 16 24 32 48 64 128 256 512; do
    out="assets/icons/aether-${size}.png"
    if command -v rsvg-convert >/dev/null; then
        rsvg-convert -w "$size" -h "$size" -b none "$svg" -o "$out"
    elif command -v magick >/dev/null; then
        magick -background none -density 384 "$svg" -resize "${size}x${size}" "$out"
    else
        echo "Install librsvg (sudo pacman -S librsvg) and run this again." >&2
        exit 1
    fi
    echo "rendered $out"
done
# refresh the installed copy too, if Aether was installed with install.sh
for size in 16 24 32 48 64 128 256 512; do
    dest="$HOME/.local/share/icons/hicolor/${size}x${size}/apps/aether.png"
    [ -f "$dest" ] && cp "assets/icons/aether-${size}.png" "$dest"
done
dest="$HOME/.local/share/icons/hicolor/scalable/apps/aether.svg"
[ -f "$dest" ] && cp "$svg" "$dest"
command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -q -t "$HOME/.local/share/icons/hicolor" 2>/dev/null || true
echo "done"

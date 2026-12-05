<p align="center">
  <img src="assets/aether.svg" width="112" alt="Aether logo">
</p>

<h1 align="center">Aether</h1>

<p align="center">
  A fast, keyboard-friendly file manager for Linux, with drive management, split panes and local search inside your files.
</p>

<p align="center">
  <a href="https://github.com/your-github-username/aether/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/your-github-username/aether/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/your-github-username/aether/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/your-github-username/aether"></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue"></a>
</p>

<!-- Add a screenshot: save it as docs/screenshot.png and uncomment the line below. -->
<!-- <p align="center"><img src="docs/screenshot.png" width="900" alt="Aether screenshot"></p> -->

## Features

**Everyday file management**
- Tabs and a split view (`F3`) for working with two folders side by side
- Icon, compact and details views, with zoom on `Ctrl` + scroll wheel
- Thumbnails for images, videos and PDFs, shared with other file managers through the freedesktop cache
- Copy, move, rename, duplicate and link, all running in the background with speed and time remaining
- Clear choices when a name already exists: replace, skip, keep both or merge folders
- Undo (`Ctrl+Z`) for renames, moves, copies, new items and trashing
- Trash that follows the freedesktop spec: restore, delete or empty, including trash on USB drives
- Batch rename with find/replace, regular expressions, numbering or case changes
- Archives: extract zip, tar, 7z, rar and iso; create zip, tar.gz, tar.xz, tar.zst or 7z
- Open With, using your installed applications and default apps (`mimeapps.list`)
- Properties dialog with folder sizes and a permission editor
- Copy and paste works with Dolphin, Nautilus and Thunar; pasting an image or text creates a file
- Drag and drop: ask, or use `Ctrl` to copy, `Shift` to move, `Ctrl+Shift` to link
- Filter bar (`Ctrl+I`), recursive file-name search (`Ctrl+F`, uses `fd` when installed) and a command palette (`Ctrl+P`)
- Information panel (`F11`) with image and syntax-highlighted text previews
- Reopens your tabs from the last session

**Drives**
- USB sticks, SD cards, external disks and optical discs, mounted automatically when plugged in
- Internal partitions, including other operating systems in a dual boot: Windows NTFS, ext4, btrfs, xfs, FAT and exFAT
- Encrypted LUKS and BitLocker volumes, unlocked with your passphrase
- A usage bar for each drive and safe removal with one click
- Detects a hibernated Windows (Fast Startup) and offers to open it read-only so nothing gets corrupted
- Network mounts (sshfs, smb, nfs) appear automatically
- Uses UDisks and polkit, the same stack as Dolphin and Nautilus, so it needs no root and no sudo

**Search inside your files** (optional)
- Ask in plain words, for example *"function that verifies passwords"*, and it finds the right file and line
- Runs entirely on your machine through [Ollama](https://ollama.com) and `nomic-embed-text`
- Covers code, Markdown, text and PDFs; with Ollama off it falls back to keyword search
- An optional background service keeps the index up to date while Aether is closed
- Searchable clipboard history

**Made to be customised**
- Every shortcut can be changed, with conflict detection and import/export; see [docs/KEYBINDINGS.md](docs/KEYBINDINGS.md)
- Dark and light themes, and it follows your icon theme (Papirus and Breeze recommended)
- The menu bar can be hidden (`Ctrl+M`)

**Updates built in**: Help → Check for Updates downloads the latest GitHub release, verifies its checksum, installs it and keeps the previous version for a one-click rollback.

## Install

### Arch Linux (recommended)

```bash
git clone https://github.com/your-github-username/aether.git
cd aether
./scripts/install.sh
```

The installer:
- installs the system packages it needs with `pacman` (`python-pyqt6`, `udisks2`, `ntfs-3g`, `exfatprogs`, thumbnailers, …)
- puts Aether in `~/.local/share/aether`
- adds an `aether` command and a menu entry with the icon

It needs no root access apart from the `pacman` step. To make Aether the default file manager:

```bash
xdg-mime default aether.desktop inode/directory
```

For searching inside files, also run:

```bash
sudo pacman -S ollama        # or ollama-cuda / ollama-rocm on a GPU, which is much faster
sudo systemctl enable --now ollama
ollama pull nomic-embed-text
```

### Other distributions

You need Python 3.10+, PyQt6, udisks2 and polkit. The same `./scripts/install.sh --no-deps` works once those are installed.

### Run without installing

```bash
python main.py
```

## Updating

| How you installed | How to update |
|---|---|
| `install.sh` | **Help → Check for Updates → Install Update**, then restart. *Restore Previous Version* undoes it. |
| `git clone` + `python main.py` | Use the same menu; it runs `git pull`. Or run `git pull` yourself. |
| AUR / pacman | Update it through your package manager. |

## Configuration

Most settings are under **Tools → Settings** (`Ctrl+,`). Everything is saved in `~/.config/aether/config.json`, which you can edit by hand.

| File | What it holds |
|---|---|
| `~/.config/aether/config.json` | settings and keybindings |
| `~/.local/state/aether/` | session, log (`aether.log`) |
| `~/.local/share/aether/chroma/` | content-search index |
| `~/.cache/thumbnails/` | thumbnails (shared with other apps) |

### Background indexing

```bash
aether --install-service     # or Settings → Content Search → "Keep indexing in the background"
aether --uninstall-service
```

This installs a systemd user service (`aether-indexer`) that starts when you log in. It runs at low CPU and disk priority. While it runs, the window uses its index instead of building its own.

## Troubleshooting

| Problem | Fix |
|---|---|
| "Not authorized" when opening a partition | You need a polkit agent. Most desktops ship one; on Hyprland or Sway install `polkit-kde-agent` or `hyprpolkitagent` and start it at login. |
| Windows partition opens read-only or not at all | Windows was hibernated or has Fast Startup enabled. Shut Windows down fully (Shift + Shut down), or turn off Fast Startup. |
| exFAT or NTFS drive will not mount | `sudo pacman -S exfatprogs ntfs-3g` |
| Icons look plain | `sudo pacman -S papirus-icon-theme`, then choose it in Settings → Appearance |
| Content search says unavailable | Start Ollama (`systemctl enable --now ollama`) and run `ollama pull nomic-embed-text` |

## Development

```bash
python -m venv --system-site-packages .venv && . .venv/bin/activate
pip install -r requirements.txt ruff
ruff check .
python -m unittest discover -s tests -t .
python main.py -v
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [docs/GIT_GUIDE.md](docs/GIT_GUIDE.md).

## License

[MIT](LICENSE)

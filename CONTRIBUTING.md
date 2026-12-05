# Contributing

Thanks for helping. Bug reports, ideas and pull requests are all welcome.

## Setup

```bash
git clone https://github.com/your-github-username/aether.git
cd aether
python -m venv --system-site-packages .venv && . .venv/bin/activate
pip install -r requirements.txt ruff
python main.py -v
```

## Before opening a pull request

1. Create a branch: `git switch -c fix/usb-eject-message`
2. Keep the change focused on one thing
3. `ruff check .` and `python -m unittest discover -s tests -t .` must pass
4. Add a line under **Unreleased** in `CHANGELOG.md`
5. Use short commit messages in the imperative mood: `Fix eject for card readers`

## Project layout

| Path | What |
|---|---|
| `aether/devices.py` | drive detection and mounting (lsblk + udisksctl) |
| `aether/fileops.py` | copy/move/trash/delete jobs, conflicts, undo |
| `aether/trash.py` | freedesktop trash |
| `aether/apps.py` | .desktop files, default apps, Open With |
| `aether/archives.py` | extract and compress |
| `aether/keybindings.py` | every action and its default shortcut |
| `aether/updater.py` | GitHub Releases updater |
| `aether/service.py`, `backend.py`, `daemon.py`, `database.py`, `embedder.py`, `parser.py` | content search |
| `aether/ui/` | the Qt interface |

The non-UI modules do not import Qt, so they can be tested without a display.

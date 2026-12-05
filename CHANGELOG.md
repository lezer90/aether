# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- **Rice Studio** (Tools → Rice Studio…, Ctrl+Shift+R): rice Aether from a GUI with live preview —
  12 palettes, 8 full presets, per-colour tweaks, glass, corner radius, font, spacing, wallpaper,
  import/export of rices as JSON
- Motion engine: animated aurora / particle / starfield backgrounds, folder slide transitions, tab fades,
  click ripples, hover glow, menu fade-in, toast notifications, startup splash, animated logo that spins
  faster while files are copying, optional cursor sparkles; four motion levels from Off to Unhinged
- `scripts/render-icons.sh` to regenerate the PNG icons

### Changed
- The logo no longer has a background tile

## [2.0.0] - 2026-12-05

### Added
- Full file manager: tabs, split view, icon/compact/details views, thumbnails, drag and drop
- Copy, move, rename, duplicate, links, batch rename and undo; operations run in the background with progress
- Trash that follows the freedesktop spec (restore, empty, per-drive trash)
- Drive management: USB and SD cards, internal and dual-boot partitions (NTFS, ext4, btrfs, exFAT, …),
  LUKS and BitLocker unlocking, safe removal, read-only fallback for hibernated Windows
- Archives: extract and compress
- Open With and default applications
- Properties dialog with a permission editor
- Fully customisable keyboard shortcuts with conflict detection and import/export
- Command palette, filter bar and recursive file-name search
- Information panel with previews
- In-app updates from GitHub Releases with checksum verification and rollback
- Optional background indexing service (systemd user unit)
- Batched embeddings, which make the first index several times faster
- New logo, dark and light themes

## [1.0.0] - 2026-11-30

### Added
- First release: semantic search over code, notes, PDFs and the clipboard

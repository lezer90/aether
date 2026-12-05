"""Comprehensive tests for Aether v2.0 upgrades (offscreen PyQt6 + backend)."""

import json
import os
import shutil
import struct
import tarfile
import tempfile
import time
import unittest
import zipfile
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from aether import archives, config, fileops, git_radar, history, keybindings, sandbox  # noqa: E402
from aether.actions import editor_argv  # noqa: E402


class BaseTmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="aether-v2-")
        self._env = dict(os.environ)
        os.environ["XDG_CONFIG_HOME"] = os.path.join(self.tmp, "config")
        os.environ["XDG_DATA_HOME"] = os.path.join(self.tmp, "data")
        os.environ["XDG_CACHE_HOME"] = os.path.join(self.tmp, "cache")
        os.environ["XDG_STATE_HOME"] = os.path.join(self.tmp, "state")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def w(self, rel: str, content: str | bytes = "hello") -> str:
        p = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        mode = "wb" if isinstance(content, bytes) else "w"
        with open(p, mode) as fh:
            fh.write(content)
        return p


class ConfigAndThemeTests(BaseTmp):
    def test_schema_accepts_theme_dict_editor_cmd_and_extensions(self):
        cfg_path = self.w("cfg.json", json.dumps({
            "theme": {"preset": "sculk", "accent": "#00bcd4", "gold": "#ffca28"},
            "editor_cmd": "codium",
            "extensions": {"sandbox": True, "canvas": True},
        }))
        cfg = config.load(cfg_path)
        self.assertEqual(cfg.warnings, [])
        self.assertIsInstance(cfg.theme, dict)
        self.assertEqual(cfg.editor_cmd, "codium")
        self.assertEqual(cfg.extensions, {"sandbox": True, "canvas": True})

    def test_editor_cmd_used_in_editor_argv(self):
        cfg_path = self.w("cfg.json", json.dumps({"editor_cmd": "sh"}))
        cfg = config.load(cfg_path)
        argv = editor_argv(cfg, "/tmp/demo.py", 42)
        self.assertEqual(argv, ["sh", "/tmp/demo.py"])

    def test_qss_generation_and_tokens(self):
        from aether.ui import theme
        c = theme.colors({"preset": "sculk", "accent": "#00bcd4"})
        self.assertEqual(c["window"], "#0a0e14")
        self.assertEqual(c["surface"], "#121820")
        self.assertEqual(c["accent"], "#00bcd4")
        self.assertEqual(c["glow"], "#80d8ff")
        self.assertEqual(c["gold"], "#ffca28")
        qss = theme.write_theme_qss(c, glass_opacity=0.82, overwrite=True)
        self.assertTrue(os.path.exists(theme.theme_qss_path()))
        self.assertIn("rgba(10, 14, 20, 0.82)", qss)
        self.assertIn("#00bcd4", qss)


class ArchiveVfsTests(BaseTmp):
    def test_zip_and_targz_virtual_listing_and_single_extract(self):
        zpath = os.path.join(self.tmp, "bundle.zip")
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("src/main.py", "print('hello archive')\n")
            zf.writestr("README.md", "# Bundle\n")
        root_entries = archives.list_archive_dir(zpath, "")
        self.assertEqual([(e.name, e.is_dir) for e in root_entries], [("src", True), ("README.md", False)])
        sub_entries = archives.list_archive_dir(zpath, "src")
        self.assertEqual([e.name for e in sub_entries], ["main.py"])
        self.assertIn(b"hello archive", archives.read_archive_member(zpath, "src/main.py"))

        out_dir = os.path.join(self.tmp, "out")
        extracted = archives.extract_member(zpath, "src/main.py", out_dir)
        self.assertTrue(os.path.isfile(extracted))
        with open(extracted) as fh:
            self.assertIn("hello archive", fh.read())

        # Also test tar.gz
        src_file = self.w("tar_src/app.txt", "tar content")
        tpath = os.path.join(self.tmp, "bundle.tar.gz")
        with tarfile.open(tpath, "w:gz") as tf:
            tf.add(src_file, arcname="pkg/app.txt")
        self.assertEqual([e.name for e in archives.list_archive_dir(tpath, "pkg")], ["app.txt"])
        self.assertEqual(archives.read_archive_member(tpath, "pkg/app.txt"), b"tar content")


class HistoryAndUndoTests(BaseTmp):
    def test_detect_filesystem_and_shadow_snapshots(self):
        fs = history.detect_filesystem(self.tmp)
        self.assertNotEqual(fs, "")
        work_dir = os.path.join(self.tmp, "proj")
        os.makedirs(work_dir)
        f1 = self.w("proj/a.txt", "v1")
        store = history.TimeTravelStore(max_mb=64, max_snapshots=2)
        s1 = store.create_snapshot(work_dir, "first")
        self.assertEqual(s1.file_count, 1)

        with open(f1, "w") as fh:
            fh.write("v2-modified")
        f2 = self.w("proj/b.txt", "added")
        diff = store.diff_snapshot(s1, work_dir)
        self.assertEqual(diff.added, ["b.txt"])
        self.assertEqual(diff.modified, ["a.txt"])

        os.unlink(f1)
        diff2 = store.diff_snapshot(s1, work_dir)
        self.assertEqual(diff2.removed, ["a.txt"])

        restored = store.restore_snapshot(s1, work_dir)
        self.assertGreaterEqual(restored, 1)
        with open(f1) as fh:
            self.assertEqual(fh.read(), "v1")
        self.assertTrue(os.path.exists(f2))

        # Retention cap max_snapshots=2
        time.sleep(0.01)
        store.create_snapshot(work_dir, "second")
        time.sleep(0.01)
        store.create_snapshot(work_dir, "third")
        self.assertEqual(len(store.list_snapshots(work_dir)), 2)

    def test_persistent_sqlite_undo_across_instances(self):
        f = self.w("u/orig.txt", "data")
        moved = os.path.join(self.tmp, "u", "renamed.txt")
        target, rec = fileops.rename(f, "renamed.txt")
        self.assertEqual(target, moved)

        db1 = history.PersistentUndoDB()
        entry_id = db1.push(rec)

        # Simulate reboot / fresh DB instance
        db2 = history.PersistentUndoDB()
        latest = db2.peek_latest()
        self.assertIsNotNone(latest)
        self.assertEqual(latest.id, entry_id)
        self.assertIn("renamed.txt", latest.diff_preview)
        self.assertEqual(fileops.undo(latest.record), [])
        db2.mark_undone(latest.id)
        self.assertTrue(os.path.exists(f))
        self.assertIsNone(db2.peek_latest())


class RadarAndSandboxTests(BaseTmp):
    def test_import_radar_detects_python_and_js_imports(self):
        os.makedirs(os.path.join(self.tmp, "repo", ".git"))
        mod = self.w("repo/pkg/auth_helper.py", "def verify():\n    return True\n")
        self.w("repo/pkg/__init__.py", "")
        caller = self.w("repo/app.py", "from pkg.auth_helper import verify\nverify()\n")
        hits = git_radar.find_importers([mod])
        self.assertTrue(any(h.importer == caller and h.line == 1 for h in hits))

    def test_sandbox_command_builder(self):
        script = self.w("test_payload.sh", "#!/bin/sh\necho DETONATED_OK\n")
        os.chmod(script, 0o755)
        if not sandbox.bwrap_available():
            self.skipTest("bwrap not installed")
        run = sandbox.build_bwrap_command(script, allow_network=False, allow_gui=False)
        try:
            self.assertIn("--unshare-net", run.argv)
            self.assertIn("--unshare-pid", run.argv)
            self.assertIn("/sandbox/test_payload.sh", run.argv)
        finally:
            run.cleanup()


class UISmokeTests(BaseTmp):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_keybindings_have_zero_conflicts(self):
        km = keybindings.Keymap()
        self.assertEqual(km.conflicts(), {})

    def test_exif_extractor_and_image_peek(self):
        from PyQt6.QtGui import QImage
        from aether.ui.infopanel import ImagePeekWidget, extract_exif

        # Minimal valid TIFF inside JPEG APP1 EXIF segment
        # Header: II * \0 + offset 8, 1 IFD entry: tag 0x010F (Make), type 2 (ASCII), count 6, offset 26 -> "Aether"
        ifd = struct.pack("<H", 1) + struct.pack("<HHII", 0x010F, 2, 6, 26) + struct.pack("<I", 0)
        tiff = b"II*\x00" + struct.pack("<I", 8) + ifd + b"Aether\x00\x00"
        app1_payload = b"Exif\x00\x00" + tiff
        jpeg = b"\xff\xd8\xff\xe1" + struct.pack(">H", len(app1_payload) + 2) + app1_payload + b"\xff\xd9"
        jp = self.w("photo.jpg", jpeg)
        exif = extract_exif(jp)
        self.assertEqual(exif.get("Make"), "Aether")

        peek = ImagePeekWidget()
        img = QImage(16, 16, QImage.Format.Format_RGBA8888)
        img.fill(0xFF00BCD4)
        peek.set_image(img)
        self.assertFalse(peek._image.isNull())

    def test_mainwindow_right_click_no_crash_and_actions_valid(self):
        from PyQt6.QtCore import QPoint
        from PyQt6.QtWidgets import QMenu
        from aether.ui.mainwindow import MainWindow

        cfg_path = self.w("cfg.json", json.dumps({
            "content_search_enabled": False,
            "restore_session": False,
            "check_updates": False,
            "start_dir": self.tmp,
        }))
        cfg = config.load(cfg_path)
        sample = self.w("hello.txt", "world")
        win = MainWindow(cfg, [self.tmp])
        try:
            seen_actions: list[str] = []

            def fake_exec(menu_self, _pos):
                seen_actions.extend(a.text() for a in menu_self.actions() if a.text())
                return None

            with mock.patch.object(QMenu, "exec", fake_exec):
                # Background context menu (line 1265 crash site!)
                win._file_menu(QPoint(10, 10), [], True)
                self.assertIn("Paste", seen_actions)

                seen_actions.clear()
                # File context menu
                win._file_menu(QPoint(10, 10), [sample], False)
                for expected in (
                    "Copy", "Paste", "Rename", "Delete", "Copy Path",
                    "Open in Terminal", "Open in VSCodium", "Open in Isolated Sandbox",
                ):
                    self.assertIn(expected, seen_actions)

            # Toggle Spatial Canvas & Timeline
            win.toggle_canvas()
            self.assertTrue(win.pane.canvas_mode)
            win.pane.canvas.add_note
            win.pane.canvas.save_layout()
            self.assertTrue(os.path.exists(os.path.join(self.tmp, ".aether_canvas.json")))
            win.toggle_canvas()
            self.assertFalse(win.pane.canvas_mode)

            win.toggle_timeline()
            self.assertFalse(win.timeline.isHidden())

            # Open FloatingLauncher
            win.show_palette()
            self.assertFalse(win.launcher.isHidden())
            win.launcher.close_launcher()
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()

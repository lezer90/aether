import hashlib
import http.server
import os
import shutil
import sys
import tarfile
import tempfile
import threading
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aether import apps, archives, devices, fileops, keybindings, trash, updater  # noqa: E402


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="aether-fm-")
        self._env = dict(os.environ)
        os.environ["XDG_DATA_HOME"] = os.path.join(self.tmp, "data")
        os.environ["XDG_CONFIG_HOME"] = os.path.join(self.tmp, "config")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def w(self, rel, text="x"):
        p = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(text)
        return p

    def r(self, rel):
        with open(os.path.join(self.tmp, rel)) as fh:
            return fh.read()


LSBLK = {"blockdevices": [
    {"name": "nvme0n1", "path": "/dev/nvme0n1", "type": "disk", "tran": "nvme", "rm": False, "hotplug": False,
     "model": "Samsung 980", "size": 1000204886016, "fstype": None, "children": [
        {"name": "nvme0n1p1", "path": "/dev/nvme0n1p1", "type": "part", "fstype": "vfat", "size": 300000000,
         "mountpoints": ["/boot"], "parttype": "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"},
        {"name": "nvme0n1p2", "path": "/dev/nvme0n1p2", "type": "part", "fstype": None, "size": 16777216,
         "parttype": "e3c9e316-0b5c-4db8-817d-f92df00215ae", "mountpoints": [None]},
        {"name": "nvme0n1p3", "path": "/dev/nvme0n1p3", "type": "part", "fstype": "ntfs", "size": 400000000000,
         "label": None, "partlabel": "Basic data partition", "uuid": "AAAA", "mountpoints": [None]},
        {"name": "nvme0n1p4", "path": "/dev/nvme0n1p4", "type": "part", "fstype": "ntfs", "size": 700000000,
         "parttype": "de94bba4-06d1-4d40-a16a-bfd50179d6ac", "mountpoints": [None]},
        {"name": "nvme0n1p5", "path": "/dev/nvme0n1p5", "type": "part", "fstype": "btrfs", "size": 500000000000,
         "mountpoints": ["/", "/home"]},
        {"name": "nvme0n1p6", "path": "/dev/nvme0n1p6", "type": "part", "fstype": "swap", "mountpoints": ["[SWAP]"]},
    ]},
    {"name": "sda", "path": "/dev/sda", "type": "disk", "tran": "usb", "rm": True, "model": "SanDisk Ultra",
     "size": 32000000000, "children": [
        {"name": "sda1", "path": "/dev/sda1", "type": "part", "fstype": "exfat", "label": "STICK",
         "size": 32000000000, "mountpoints": ["/run/media/u/STICK"], "uuid": "1234"}]},
    {"name": "sdb", "path": "/dev/sdb", "type": "disk", "tran": "usb", "rm": False, "hotplug": True,
     "size": 1000000000000, "children": [
        {"name": "sdb1", "path": "/dev/sdb1", "type": "part", "fstype": "crypto_LUKS", "size": 1000000000000,
         "mountpoints": [None], "children": [
            {"name": "luks-x", "path": "/dev/mapper/luks-x", "type": "crypt", "fstype": "ext4", "label": "Backup",
             "size": 999000000000, "mountpoints": [None]}]}]},
    {"name": "sdc", "path": "/dev/sdc", "type": "disk", "tran": "sata", "size": 2000000000000, "children": [
        {"name": "sdc1", "path": "/dev/sdc1", "type": "part", "fstype": "BitLocker", "size": 2000000000000,
         "mountpoints": [None]}]},
    {"name": "loop0", "path": "/dev/loop0", "type": "loop", "fstype": "squashfs", "mountpoints": ["/snap/x"]},
]}


class DeviceTests(unittest.TestCase):
    def test_parse(self):
        devs = devices.parse_lsblk(LSBLK)
        by = {d.path: d for d in devs}
        self.assertEqual(set(by), {"/dev/sda1", "/dev/mapper/luks-x", "/dev/nvme0n1p3", "/dev/sdc1"})
        usb = by["/dev/sda1"]
        self.assertEqual((usb.kind, usb.display_name, usb.mountpoint), ("usb", "STICK", "/run/media/u/STICK"))
        self.assertTrue(usb.ejectable)
        win = by["/dev/nvme0n1p3"]
        self.assertEqual(win.kind, "internal")
        self.assertEqual(win.display_name, "400 GB NTFS Volume")
        self.assertFalse(win.mounted)
        luks = by["/dev/mapper/luks-x"]
        self.assertTrue(luks.encrypted and not luks.locked)
        self.assertEqual(luks.container, "/dev/sdb1")
        self.assertEqual(luks.disk, "/dev/sdb")
        bl = by["/dev/sdc1"]
        self.assertTrue(bl.locked)
        self.assertEqual(devs[0].kind, "usb")  # removable first
        self.assertEqual([d.path for d in devices.parse_lsblk(LSBLK, show_internal=False)],
                         ["/dev/sda1", "/dev/mapper/luks-x"])

    def test_friendly_errors(self):
        dev = devices.parse_lsblk(LSBLK)[-1]
        e = devices._friendly("Error mounting: wrong fs type, bad option", dev)
        self.assertIn("driver", str(e))
        e = devices._friendly("The disk contains an unclean file system (0, 0). Metadata kept in Windows cache, "
                              "refused to mount.", dev)
        self.assertTrue(e.can_retry_readonly)
        e = devices._friendly("GDBus.Error:org.freedesktop.UDisks2.Error.NotAuthorizedCanObtain: Not authorized", dev)
        self.assertIn("polkit", str(e))

    def test_network_mounts(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as fh:
            fh.write("/dev/sda1 / ext4 rw 0 0\nuser@host:/srv /mnt/srv\\040x fuse.sshfs rw 0 0\n")
        try:
            net = devices.network_mounts(fh.name)
            self.assertEqual(len(net), 1)
            self.assertEqual(net[0].mountpoint, "/mnt/srv x")
        finally:
            os.unlink(fh.name)


class FileOpsTests(Tmp):
    def test_copy_with_conflicts(self):
        self.w("src/a.txt", "new")
        self.w("src/dir/inner.txt", "inner-new")
        self.w("dst/a.txt", "old")
        self.w("dst/dir/inner.txt", "inner-old")
        self.w("dst/dir/keep.txt", "keep")
        answers = {"a.txt": "rename", "dir": "merge", "inner.txt": "overwrite"}

        def handler(req):
            req.answer = answers[os.path.basename(req.destination)]
            req.event.set()

        job = fileops.TransferJob([os.path.join(self.tmp, "src/a.txt"), os.path.join(self.tmp, "src/dir")],
                                  os.path.join(self.tmp, "dst"), move=False)
        job.conflict_handler = handler
        job.run_sync()
        self.assertEqual(job.errors, [])
        self.assertEqual(self.r("dst/a.txt"), "old")
        self.assertEqual(self.r("dst/a (2).txt"), "new")
        self.assertEqual(self.r("dst/dir/inner.txt"), "inner-new")
        self.assertEqual(self.r("dst/dir/keep.txt"), "keep")
        self.assertFalse(any(n.endswith(".aether-part") for n in os.listdir(os.path.join(self.tmp, "dst"))))
        self.assertEqual(job.fraction, 1.0)

    def test_paste_into_same_folder_duplicates(self):
        p = self.w("d/file.tar.gz", "z")
        job = fileops.TransferJob([p], os.path.join(self.tmp, "d"), move=False).run_sync()
        self.assertEqual(sorted(os.listdir(os.path.join(self.tmp, "d"))), ["file (2).tar.gz", "file.tar.gz"])
        self.assertEqual(fileops.undo(job.undo), [])
        self.assertEqual(os.listdir(os.path.join(self.tmp, "d")), ["file.tar.gz"])

    def test_move_and_undo(self):
        p = self.w("a/x.txt", "x")
        os.makedirs(os.path.join(self.tmp, "b"))
        job = fileops.TransferJob([p], os.path.join(self.tmp, "b"), move=True).run_sync()
        self.assertFalse(os.path.exists(p))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "b/x.txt")))
        self.assertEqual(fileops.undo(job.undo), [])
        self.assertTrue(os.path.exists(p))

    def test_into_itself_refused(self):
        os.makedirs(os.path.join(self.tmp, "a/b"))
        job = fileops.TransferJob([os.path.join(self.tmp, "a")], os.path.join(self.tmp, "a/b"), move=True).run_sync()
        self.assertIn("into itself", job.errors[0])
        self.assertTrue(os.path.isdir(os.path.join(self.tmp, "a/b")))

    def test_cancel_cleans_partial(self):
        big = os.path.join(self.tmp, "big.bin")
        with open(big, "wb") as fh:
            fh.write(os.urandom(5 * 1024 * 1024))
        os.makedirs(os.path.join(self.tmp, "out"))
        job = fileops.TransferJob([big], os.path.join(self.tmp, "out"), move=False)
        job.cancel()
        job.run_sync()
        self.assertTrue(job.cancelled)
        self.assertEqual(os.listdir(os.path.join(self.tmp, "out")), [])

    def test_trash_and_undo(self):
        p = self.w("t/file.txt")
        job = fileops.TrashJob([p]).run_sync()
        self.assertFalse(os.path.exists(p))
        items = trash.list_items()
        self.assertEqual([i.original for i in items], [p])
        self.assertEqual(trash.count(), 1)
        self.assertEqual(fileops.undo(job.undo), [])
        self.assertTrue(os.path.exists(p))
        fileops.TrashJob([p]).run_sync()
        self.assertEqual(trash.restore_item(trash.list_items()[0]), p)
        fileops.TrashJob([p]).run_sync()
        self.assertEqual(trash.empty(), [])
        self.assertEqual(trash.count(), 0)

    def test_rename_batch_and_links(self):
        a, b = self.w("r/a.txt", "A"), self.w("r/b.txt", "B")
        d = os.path.join(self.tmp, "r")
        pairs, err = fileops.plan_batch_rename(d, ["a.txt", "b.txt"], ["b.txt", "a.txt"])
        self.assertIsNone(err)
        rec, errors = fileops.apply_batch_rename(d, pairs)
        self.assertEqual(errors, [])
        self.assertEqual(self.r("r/a.txt"), "B")
        self.assertEqual(fileops.plan_batch_rename(d, ["a.txt"], ["x/y"])[1], "Invalid name: “x/y”")
        new, rec = fileops.rename(a, "c.txt")
        self.assertTrue(new.endswith("c.txt"))
        fileops.undo(rec)
        self.assertTrue(os.path.exists(a))
        with self.assertRaises(FileExistsError):
            fileops.rename(a, "b.txt")
        made, rec, errs = fileops.make_links([b], d)
        self.assertEqual(os.path.basename(made[0]), "Link to b.txt")
        self.assertTrue(os.path.islink(made[0]))
        path, rec = fileops.make_dir(d, "x/y/z")
        self.assertTrue(os.path.isdir(path))
        with self.assertRaises(ValueError):
            fileops.make_dir(d, "../evil")

    def test_chmod(self):
        p = self.w("m/f.sh")
        os.chmod(p, 0o644)
        self.assertEqual(fileops.chmod_tree([p], 0o100, 0o004, False), [])
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o740)


class ArchiveTests(Tmp):
    def test_roundtrip_and_flatten(self):
        self.w("proj/a.txt", "a")
        self.w("proj/sub/b.txt", "b")
        for ext in (".zip", ".tar.gz", ".tar.xz"):
            arc = os.path.join(self.tmp, "proj" + ext)
            archives.compress([os.path.join(self.tmp, "proj")], arc)
            out_parent = os.path.join(self.tmp, "out" + ext)
            os.makedirs(out_parent)
            out = archives.extract(arc, out_parent)
            self.assertEqual(os.path.basename(out), "proj")  # no proj/proj nesting
            with open(os.path.join(out, "sub/b.txt")) as fh:
                self.assertEqual(fh.read(), "b")

    def test_traversal_blocked(self):
        arc = os.path.join(self.tmp, "evil.zip")
        with zipfile.ZipFile(arc, "w") as zf:
            zf.writestr("../../escape.txt", "x")
        with self.assertRaises(archives.ArchiveError):
            archives.extract(arc, self.tmp)
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.tmp), "escape.txt")))


class AppsTests(Tmp):
    def test_registry(self):
        appdir = os.path.join(self.tmp, "data", "applications")
        os.makedirs(appdir)
        with open(os.path.join(appdir, "viewer.desktop"), "w") as fh:
            fh.write("[Desktop Entry]\nType=Application\nName=Viewer\nExec=viewer --open %U\n"
                     "MimeType=image/png;image/jpeg;\n")
        with open(os.path.join(appdir, "ed.desktop"), "w") as fh:
            fh.write("[Desktop Entry]\nType=Application\nName=Ed\nExec=ed %f\nTerminal=true\nMimeType=text/plain;\n")
        os.environ["XDG_DATA_DIRS"] = os.path.join(self.tmp, "none")
        reg = apps.AppRegistry()
        self.assertEqual([a.id for a in reg.for_mime(["image/png"])], ["viewer.desktop"])
        v = reg.apps["viewer.desktop"]
        self.assertEqual(v.argv(["/a b.png", "/c.png"]), ["viewer", "--open", "file:///a%20b.png", "file:///c.png"])
        self.assertEqual(reg.apps["ed.desktop"].argv(["/x.txt"]), ["ed", "/x.txt"])
        os.environ["PATH"] = ""  # force the mimeapps.list writer instead of xdg-mime
        reg.set_default(reg.apps["ed.desktop"], "image/png")
        self.assertEqual(reg.default_for(["image/png"]).id, "ed.desktop")
        self.assertEqual(reg.for_mime(["image/png"])[0].id, "ed.desktop")


class KeybindingTests(unittest.TestCase):
    def test_normalize_and_overrides(self):
        self.assertEqual(keybindings.normalize("shift+ctrl+n"), "Ctrl+Shift+N")
        self.assertEqual(keybindings.normalize("Ctrl++"), "Ctrl++")
        self.assertEqual(keybindings.normalize("delete"), "Del")
        km = keybindings.Keymap({"view.toggle_hidden": "alt+h", "view.split": [], "bogus": "x"})
        self.assertEqual(km.get("view.toggle_hidden"), ["Alt+H"])
        self.assertEqual(km.get("view.split"), [])
        self.assertTrue(any("bogus" in w for w in km.warnings))
        self.assertEqual(km.overrides(), {"view.toggle_hidden": ["Alt+H"], "view.split": []})
        km.set("view.icons", ["Ctrl+H"])
        self.assertEqual(km.who_uses("ctrl+h", exclude="view.icons"), [])
        self.assertEqual(keybindings.Keymap().conflicts(), {})  # defaults never conflict


class UpdaterTests(Tmp):
    def test_versions(self):
        self.assertTrue(updater.is_newer("v2.0.1", "2.0.0"))
        self.assertTrue(updater.is_newer("2.1.0", "2.1.0-rc1"))
        self.assertFalse(updater.is_newer("2.0.0", "2.0.0"))
        self.assertFalse(updater.is_newer("1.9.9", "2.0.0"))

    def test_managed_update_and_rollback(self):
        # build a release tarball like the release workflow does
        src = os.path.join(self.tmp, "build", "aether-9.0.0")
        os.makedirs(os.path.join(src, "aether"))
        with open(os.path.join(src, "aether", "__init__.py"), "w") as fh:
            fh.write("__version__ = '9.0.0'\n")
        tar_path = os.path.join(self.tmp, "aether-9.0.0.tar.gz")
        with tarfile.open(tar_path, "w:gz") as tf:
            tf.add(src, "aether-9.0.0")
        with open(tar_path, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
        with open(os.path.join(self.tmp, "SHA256SUMS"), "w") as fh:
            fh.write(f"{digest}  aether-9.0.0.tar.gz\n")
        handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=self.tmp, **k)  # noqa: E731
        http.server.SimpleHTTPRequestHandler.log_message = lambda *a: None
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        home = os.path.join(self.tmp, "install")
        os.makedirs(os.path.join(home, "versions", "2.0.0"))
        os.symlink("versions/2.0.0", os.path.join(home, "current"))
        old_home, updater.INSTALL_HOME = updater.INSTALL_HOME, home
        try:
            rel = updater.Release("9.0.0", "v9.0.0", "v9", "", "", f"{base}/aether-9.0.0.tar.gz",
                                  f"{base}/SHA256SUMS", "")
            target = updater.apply_managed(rel)
            self.assertEqual(os.path.realpath(os.path.join(home, "current")), os.path.realpath(target))
            self.assertTrue(os.path.exists(os.path.join(target, ".aether-install")))
            prev = updater.rollback()
            self.assertTrue(prev.endswith("2.0.0"))
            # tampered download is rejected and nothing changes
            with open(os.path.join(self.tmp, "SHA256SUMS"), "w") as fh:
                fh.write("0" * 64 + "  aether-9.0.0.tar.gz\n")
            with self.assertRaises(updater.UpdateError):
                updater.apply_managed(rel)
            self.assertTrue(os.path.realpath(os.path.join(home, "current")).endswith("2.0.0"))
        finally:
            updater.INSTALL_HOME = old_home
            srv.shutdown()
            srv.server_close()


class PaneTests(unittest.TestCase):
    def test_breadcrumb_and_filepane_init(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        from aether.config import load_ui_config
        from aether.ui.pane import Breadcrumb, FilePane
        from aether.ui.views import ThumbnailManager

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        crumb = Breadcrumb()
        crumb.set_location("/tmp")
        self.assertEqual(crumb.location, "/tmp")
        cfg, _ = load_ui_config()
        thumbs = ThumbnailManager()
        pane = FilePane(cfg, thumbs)
        pane.navigate("/tmp")
        self.assertEqual(pane.location, "/tmp")


if __name__ == "__main__":
    unittest.main()

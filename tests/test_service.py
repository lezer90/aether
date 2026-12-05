"""Background service: JSON-RPC over the unix socket, single index owner, and the remote backend."""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from aether import config, database, service, trash
from aether.backend import BackendUnavailable, LocalBackend, RemoteBackend
from tests.fakes import FakeClient, FakeOllama


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="aether-svc-")
        self.env = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": os.path.join(self.tmp, "run")})
        self.env.start()
        os.makedirs(os.path.join(self.tmp, "run"))
        os.makedirs(os.path.join(self.tmp, "watch"))
        with open(os.path.join(self.tmp, "watch", "auth.py"), "w") as fh:
            fh.write("def login(user, password):\n    return verify_password(user, password)\n")
        self.srv = FakeOllama()
        path = os.path.join(self.tmp, "cfg.json")
        with open(path, "w") as fh:
            json.dump({"watch_dirs": [os.path.join(self.tmp, "watch")], "notes_dir": os.path.join(self.tmp, "n"),
                       "ollama_host": self.srv.url, "chroma_path": os.path.join(self.tmp, "chroma"),
                       "enable_clipboard_watcher": False, "enable_file_watcher": False}, fh)
        self.cfg = config.load(path)
        orig = database.AetherDB.__init__

        def patched(db, *a, **k):
            k["client"] = FakeClient()
            orig(db, *a, **k)
        self.patch = mock.patch.object(database.AetherDB, "__init__", patched)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.env.stop()
        self.srv.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_rpc_roundtrip_and_lock(self):
        lock = service.IndexLock()
        self.assertTrue(lock.acquire())
        svc = service.IndexService(self.cfg)
        t = threading.Thread(target=svc.serve, daemon=True)
        t.start()
        client = service.ServiceClient()
        deadline = time.time() + 5
        while time.time() < deadline and not client.alive():
            time.sleep(0.05)
        self.assertTrue(client.alive())
        self.assertEqual(os.stat(service.socket_path()).st_mode & 0o777, 0o600)

        # the window must not open its own index while the service owns it
        with self.assertRaises(BackendUnavailable):
            LocalBackend(self.cfg)

        remote = RemoteBackend(client)
        deadline = time.time() + 10
        while time.time() < deadline and remote.count() == 0:
            time.sleep(0.1)
        hits = remote.search("verify password login", None, 5)
        self.assertTrue(hits and hits[0].path.endswith("auth.py"))
        self.assertTrue(remote.status().running)
        with self.assertRaises(RuntimeError):
            client.call("no_such_method")
        client.call("shutdown")
        t.join(5)
        self.assertFalse(t.is_alive())
        lock.release()
        self.assertFalse(os.path.exists(service.socket_path()))

    def test_unit_file(self):
        text = service.unit_text()
        self.assertIn("--service", text)
        self.assertIn("WantedBy=default.target", text)
        self.assertIn("IOSchedulingClass=idle", text)


class TrashListTests(unittest.TestCase):
    def test_list_restore_empty(self):
        tmp = tempfile.mkdtemp(prefix="aether-trash-")
        try:
            with mock.patch.dict(os.environ, {"XDG_DATA_HOME": os.path.join(tmp, "data")}):
                for name in ("a.txt", "b.txt"):
                    with open(os.path.join(tmp, name), "w") as fh:
                        fh.write(name)
                    trash.put(os.path.join(tmp, name))
                items = trash.list_items()
                self.assertEqual(sorted(i.name for i in items), ["a.txt", "b.txt"])
                self.assertEqual(trash.count(), 2)
                restored = trash.restore_item(next(i for i in items if i.name == "a.txt"))
                self.assertTrue(os.path.exists(restored))
                self.assertEqual(trash.empty(), [])
                self.assertEqual(trash.count(), 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

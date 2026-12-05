import json
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aether import config, parser  # noqa: E402
from aether.actions import ActionRouter, editor_argv  # noqa: E402
from aether.daemon import AetherDaemon  # noqa: E402
from aether.database import AetherDB  # noqa: E402
from aether.embedder import EmbeddingError, OllamaEmbedder  # noqa: E402
from tests.fakes import FakeClient, FakeOllama  # noqa: E402


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="aether-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, rel, content, mode="w"):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, mode) as fh:
            fh.write(content)
        return path


class ConfigTests(TempDirCase):
    def test_defaults_created_and_expanded(self):
        path = os.path.join(self.tmp, "cfg", "config.json")
        cfg = config.load(path)
        self.assertTrue(os.path.exists(path))
        self.assertEqual(cfg.chunk_size, 800)
        self.assertEqual(cfg.chunk_overlap, 100)
        self.assertTrue(cfg.enable_clipboard_watcher)
        self.assertFalse(cfg.chroma_path.startswith("~"))
        self.assertTrue(all(not d.startswith("~") for d in cfg.watch_dirs))

    def test_bad_values_fall_back(self):
        path = self.write("c.json", json.dumps({"chunk_size": "big", "nope": 1, "chunk_overlap": 900,
                                                "watch_dirs": ["~/x"], "ollama_host": "localhost:11434/"}))
        cfg = config.load(path)
        self.assertEqual(cfg.chunk_size, 800)
        self.assertEqual(cfg.chunk_overlap, 100)
        self.assertEqual(cfg.watch_dirs, [os.path.expanduser("~/x")])
        self.assertEqual(cfg.ollama_host, "http://localhost:11434")
        self.assertGreaterEqual(len(cfg.warnings), 3)

    def test_broken_json(self):
        path = self.write("c.json", "{nope")
        cfg = config.load(path)
        self.assertEqual(cfg.embed_model, "nomic-embed-text")
        self.assertTrue(cfg.warnings)

    def test_index_dirs_dedup_nested(self):
        path = self.write("c.json", json.dumps({"watch_dirs": [self.tmp, os.path.join(self.tmp, "a")],
                                                "notes_dir": os.path.join(self.tmp, "notes")}))
        cfg = config.load(path)
        self.assertEqual(cfg.all_index_dirs, [self.tmp])


class ParserTests(TempDirCase):
    def test_code_chunks_have_line_numbers(self):
        lines = [f"def f{i}():\n    return {i}\n" for i in range(200)]
        p = self.write("a.py", "".join(lines))
        chunks = parser.parse_file(p, 800, 100)
        self.assertGreater(len(chunks), 3)
        self.assertEqual(chunks[0]["line"], 1)
        self.assertEqual(chunks[0]["source_type"], "python")
        with open(p) as fh:
            src = fh.read().split("\n")
        for c in chunks:
            self.assertLessEqual(len(c["text"]), 800 + 100)
            # the reported line really is where the chunk starts
            self.assertEqual(src[c["line"] - 1], c["text"].split("\n")[0])
        # overlap: each chunk starts at or before the previous one's last line
        for a, b in zip(chunks, chunks[1:]):
            self.assertLessEqual(b["line"], a["line"] + a["text"].count("\n"))
        # all content covered
        covered = set()
        for c in chunks:
            covered.update(range(c["line"], c["line"] + c["text"].count("\n") + 1))
        self.assertTrue(all(i in covered for i in range(1, len(src)) if src[i - 1].strip()))

    def test_long_line_is_split(self):
        p = self.write("min.js", "x" * 5000)
        chunks = parser.parse_file(p, 800, 100)
        self.assertGreater(len(chunks), 5)
        self.assertTrue(all(c["line"] == 1 for c in chunks))

    def test_markdown_sections_and_frontmatter(self):
        md = "---\ntags: [a]\n---\n# Title\nintro\n\n## Setup\ninstall with pacman\n\n```\n# not a heading\n```\n"
        p = self.write("note.md", md)
        chunks = parser.parse_file(p, 800, 100)
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0]["line"], 4)
        self.assertEqual(chunks[1]["line"], 7)
        self.assertIn("[Title]", chunks[1]["text"])
        self.assertIn("# not a heading", chunks[1]["text"])
        self.assertEqual(chunks[0]["source_type"], "markdown")

    def test_skips_binary_empty_unsupported(self):
        self.assertEqual(parser.parse_file(self.write("b.py", b"\x00\x01ELF", "wb")), [])
        self.assertEqual(parser.parse_file(self.write("e.py", "")), [])
        self.assertEqual(parser.parse_file(self.write("w.py", "   \n\n")), [])
        self.assertEqual(parser.parse_file(self.write("x.bin", "text")), [])
        self.assertEqual(parser.parse_file(self.write("package-lock.json", "{}")), [])

    def test_iter_files_ignores_dirs(self):
        self.write("src/main.rs", "fn main() {}")
        self.write("node_modules/x/index.js", "x")
        self.write(".git/config", "x")
        self.write("venv/lib/a.py", "x")
        self.write("__pycache__/a.py", "x")
        self.write(".hidden/a.py", "x")
        self.write("notes/a.md", "# a")
        files = sorted(os.path.relpath(f, self.tmp) for f in parser.iter_files(self.tmp, parser.DEFAULT_IGNORE_DIRS))
        self.assertEqual(files, ["notes/a.md", "src/main.rs"])
        self.assertTrue(parser.is_ignored_path(os.path.join(self.tmp, "node_modules", "a.js"), {"node_modules"}))

    def test_pdf(self):
        try:
            from pypdf import PdfWriter
            from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        except ImportError:
            self.skipTest("pypdf missing")
        writer = PdfWriter()
        for text in ("Quantum flux capacitor manual", "Second page about sculk sensors"):
            page = writer.add_blank_page(612, 792)
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode())
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                     NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject(
                {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
            page[NameObject("/Contents")] = writer._add_object(stream)
        p = os.path.join(self.tmp, "doc.pdf")
        with open(p, "wb") as fh:
            writer.write(fh)
        chunks = parser.parse_file(p)
        self.assertEqual([c["line"] for c in chunks], [1, 2])
        self.assertIn("sculk", chunks[1]["text"])
        self.assertEqual(chunks[0]["source_type"], "pdf")
        self.assertEqual(parser.classify(p), "pdf")

    def test_broken_pdf_raises_parse_error(self):
        p = self.write("bad.pdf", "%PDF-1.4 garbage")
        with self.assertRaises(parser.ParseError):
            parser.parse_file(p)

    def test_looks_like_code(self):
        self.assertTrue(parser.looks_like_code("def x():\n    return 1\nimport os"))
        self.assertFalse(parser.looks_like_code("Buy milk and eggs tomorrow"))


class EmbedderTests(unittest.TestCase):
    def test_online_offline_and_missing_model(self):
        srv = FakeOllama()
        try:
            emb = OllamaEmbedder(srv.url, "nomic-embed-text", timeout=5)
            self.assertEqual(emb.check()[0], "online")
            v = emb.embed("hello world")
            self.assertEqual(len(v), 64)
            emb.embed("cached query", "query")
            calls = srv.calls
            emb.embed("cached query", "query")
            self.assertEqual(srv.calls, calls)
            missing = OllamaEmbedder(srv.url, "other-model", timeout=5)
            self.assertEqual(missing.check()[0], "no-model")
            with self.assertRaises(EmbeddingError) as cm:
                missing.embed("x")
            self.assertIn("ollama pull", str(cm.exception))
            self.assertFalse(cm.exception.offline)
        finally:
            srv.close()
        off = OllamaEmbedder("http://127.0.0.1:9", "nomic-embed-text", timeout=1)
        with self.assertRaises(EmbeddingError) as cm:
            off.embed("x")
        self.assertTrue(cm.exception.offline)
        self.assertEqual(off.check()[0], "offline")


class DatabaseTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.srv = FakeOllama()
        self.emb = OllamaEmbedder(self.srv.url, "nomic-embed-text", timeout=5)
        self.db = AetherDB(os.path.join(self.tmp, "chroma"), self.emb, 800, 100, client=FakeClient())

    def tearDown(self):
        self.srv.close()
        super().tearDown()

    def test_upsert_search_delete(self):
        a = self.write("proj/auth.py", "def login(user, password):\n    return check_password(user, password)\n")
        b = self.write("notes/garden.md", "# Garden\nTomatoes need sun and water every morning.\n")
        self.assertEqual(self.db.upsert_file(a).status, "indexed")
        self.assertEqual(self.db.upsert_file(b).status, "indexed")
        self.assertEqual(self.db.upsert_file(a).status, "unchanged")
        res = self.db.search("password login", limit=5)
        self.assertEqual(res[0].path, a)
        self.assertGreater(res[0].score, 0.3)
        self.assertEqual(res[0].category, "code")
        self.assertEqual(res[0].line, 1)
        notes = self.db.search("password login", category_filter=["notes", "pdf"])
        self.assertTrue(all(r.category in ("notes", "pdf") for r in notes))
        self.assertEqual(notes[0].path, b)
        self.db.delete_file(a)
        self.assertNotIn(a, self.db.indexed_paths())

    def test_modified_file_reindexed_and_chunks_replaced(self):
        p = self.write("x.py", "\n".join(f"line_{i} = {i}" for i in range(300)))
        self.db.upsert_file(p)
        n1 = self.db.count()
        time.sleep(0.01)
        self.write("x.py", "short = 1\n")
        os.utime(p, (time.time() + 5, time.time() + 5))
        self.assertEqual(self.db.upsert_file(p).status, "indexed")
        self.assertLess(self.db.count(), n1)
        self.assertEqual(self.db.count(), 1)

    def test_offline_never_half_indexes(self):
        p = self.write("y.py", "x = 1\n")
        self.srv.close()
        with self.assertRaises(EmbeddingError):
            self.db.upsert_file(p)
        self.assertEqual(self.db.count(), 0)

    def test_keyword_fallback_when_offline(self):
        p = self.write("z.py", "unique_token_value = 42\n")
        self.db.upsert_file(p)
        self.srv.close()
        res = self.db.search("unique_token_value")
        self.assertEqual(len(res), 1)
        self.assertIsNone(res[0].score)

    def test_clipboard_dedup_and_history(self):
        id1 = self.db.upsert_clipboard_entry("git rebase -i HEAD~3", 100.0)
        id2 = self.db.upsert_clipboard_entry("ssh-keygen -t ed25519", 200.0)
        id3 = self.db.upsert_clipboard_entry("git rebase -i HEAD~3", 300.0)
        self.assertEqual(id1, id3)
        hist = self.db.clipboard_history()
        self.assertEqual([h.id for h in hist], [id1, id2])
        self.assertEqual(hist[0].timestamp, 300.0)
        res = self.db.search("rebase", category_filter="clipboard")
        self.assertEqual(res[0].id, id1)
        self.assertEqual(self.db.trim_clipboard(1), 1)
        self.assertEqual(len(self.db.clipboard_history()), 1)

    def test_prune_missing(self):
        p = self.write("gone.py", "a = 1\n")
        self.db.upsert_file(p)
        os.unlink(p)
        self.assertEqual(self.db.prune_missing(), 1)
        self.assertEqual(self.db.count(), 0)


class DaemonTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.srv = FakeOllama()
        cfg_path = self.write("cfg.json", json.dumps({
            "watch_dirs": [os.path.join(self.tmp, "watch")], "notes_dir": os.path.join(self.tmp, "notes"),
            "chroma_path": os.path.join(self.tmp, "chroma"), "ollama_host": self.srv.url,
            "enable_clipboard_watcher": False}))
        os.makedirs(os.path.join(self.tmp, "watch"))
        os.makedirs(os.path.join(self.tmp, "notes"))
        self.cfg = config.load(cfg_path)
        self.db = AetherDB(self.cfg.chroma_path, OllamaEmbedder(self.srv.url, "nomic-embed-text", 5),
                           client=FakeClient())

    def tearDown(self):
        self.srv.close()
        super().tearDown()

    def wait_for(self, cond, timeout=10.0):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.1)
        return False

    def test_initial_scan_and_watch(self):
        pre = self.write("watch/pre.py", "def existing(): pass\n")
        d = AetherDaemon(self.cfg, self.db)
        d.start()
        try:
            self.assertTrue(self.wait_for(lambda: pre in self.db.indexed_paths()))
            self.assertEqual(d.status.watcher, "watching")
            new = self.write("notes/new.md", "# Fresh note\nabout sculk\n")
            self.assertTrue(self.wait_for(lambda: new in self.db.indexed_paths()))
            self.write("watch/node_modules/skip.js", "x")
            os.unlink(pre)
            self.assertTrue(self.wait_for(lambda: pre not in self.db.indexed_paths()))
            moved = os.path.join(self.tmp, "notes", "renamed.md")
            os.rename(new, moved)
            self.assertTrue(self.wait_for(lambda: moved in self.db.indexed_paths()
                                          and new not in self.db.indexed_paths()))
            time.sleep(1.5)
            self.assertFalse(any("node_modules" in p for p in self.db.indexed_paths()))
        finally:
            d.stop()
        self.assertFalse(d.running)

    def test_offline_parks_and_retries(self):
        self.write("watch/a.py", "a = 1\n")
        self.write("watch/b.py", "b = 2\n")
        url = self.srv.url
        self.srv.close()
        d = AetherDaemon(self.cfg, self.db)
        d.start()
        try:
            self.assertTrue(self.wait_for(lambda: d.status.parked == 2))
            self.assertIn("unreachable", d.status.last_error)
            # bring a server back on the same port and force a retry
            port = int(url.rsplit(":", 1)[1])
            from http.server import ThreadingHTTPServer
            self.srv = FakeOllama()
            self.srv.server.shutdown()
            self.srv.server.server_close()
            handler = self.srv.server.RequestHandlerClass
            server = ThreadingHTTPServer(("127.0.0.1", port), handler)
            import threading
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.srv.server = server
            d._retry_parked()
            self.assertTrue(self.wait_for(lambda: len(self.db.indexed_paths()) == 2))
        finally:
            d.stop()


class ActionTests(TempDirCase):
    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.tmp, "proj", "aether-mod", ".git"))
        os.makedirs(os.path.join(self.tmp, "proj", "website"))
        self.write("proj/website/package.json", "{}")
        os.makedirs(os.path.join(self.tmp, "proj", "random"))
        cfg_path = self.write("cfg.json", json.dumps({"watch_dirs": [os.path.join(self.tmp, "proj")],
                                                      "notes_dir": os.path.join(self.tmp, "nonexistent")}))
        self.cfg = config.load(cfg_path)
        self.router = ActionRouter(self.cfg, lambda: None)

    def test_projects_and_fuzzy(self):
        names = [os.path.basename(p) for p in self.router.projects()]
        self.assertEqual(sorted(names), ["aether-mod", "website"])
        acts = self.router.suggest(">code aet")
        self.assertEqual(acts[0].title, "aether-mod")
        self.assertEqual(self.router.suggest(">codium web")[0].title, "website")

    def test_shell(self):
        a = self.router.resolve(">sh echo hi && echo err 1>&2")
        res = a.run()
        self.assertTrue(res.ok)
        self.assertIn("hi", res.output)
        self.assertIn("err", res.output)
        self.assertFalse(self.router.resolve(">! exit 3").run().ok)
        self.assertTrue(self.router.resolve(">$ true").run().ok)

    def test_command_list_and_partial(self):
        titles = [a.title for a in self.router.suggest(">")]
        self.assertTrue(any(t.startswith(">reindex") for t in titles))
        self.assertTrue(self.router.suggest(">rein")[0].title.startswith(">reindex"))
        self.assertFalse(self.router.resolve(">reindex").run().ok)  # no daemon -> graceful error

    def test_editor_argv(self):
        os.environ["EDITOR"] = "sh"  # unknown-but-present editor
        try:
            self.assertEqual(editor_argv(self.cfg, "/x/y.py", 10)[-1], "/x/y.py")
        finally:
            del os.environ["EDITOR"]


if __name__ == "__main__":
    unittest.main()

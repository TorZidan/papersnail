"""End-to-end tests with small generated PDFs, and local folders in place of the source server and the bucket.

Run from the repository:  python -m unittest
"""
import contextlib
import fcntl
import io
import json
import os
import pty
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path
from unittest import mock

import fitz
import yaml

from indexer import home, runner
from indexer.config import check_conflicts, index_files, load_config
from indexer.errors import ConfigError
from indexer.steps import index as index_step
from indexer.steps.base import Step

REPO = Path(__file__).resolve().parents[1]
PAGEFIND = (os.environ.get("PAGEFIND") or shutil.which("pagefind")
            or os.path.expanduser("~/github/pagefind/target/release/pagefind"))
EXAMPLES = REPO / "examples" / "bitsavers"


def make_pdf(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as doc:
        page = doc.new_page()
        if text:
            page.insert_text((50, 50), text)
        doc.save(str(path))


def snapshot(folder: Path):
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.source = self.dir / "source"
        self.root = self.dir / "idx"
        self.published = self.dir / "site" / "pdf-apple"
        self.names = ["a.pdf", "sub/B.PDF", "sub/c #1 + [x]_100%.pdf", "sub/blank.pdf"]
        for name in self.names[:3]:
            make_pdf(self.source / name, f"unique words of {name} " + "hello " * 20)
        make_pdf(self.source / "sub/blank.pdf", "")
        (self.source / "ignored.txt").write_text("not a pdf")
        self.data = {
            "name": "test", "root": str(self.root),
            "steps": {
                "acquire": {"type": "rsync", "source": f"{self.source}/", "include": ["*.[pP][dD][fF]"],
                            "max_delete": 1},
                "ocr": {"type": "none"},
                "extract": {"type": "pdf_to_html", "workers": 2, "max_failed_percent": 30},
                "index": {"type": "pagefind", "binary": PAGEFIND, "short_name": "apple",
                          "files_path": "pdf/apple",
                          "site": {"title": "T <1>", "source_label": "L", "source_url": "https://example.org/"}},
                "publish": {"type": "rclone", "destination": str(self.published), "transfers": 4},
            },
        }
        self.write_config()

    def write_config(self):
        self.config = self.dir / "config.yaml"
        self.config.write_text(yaml.safe_dump(self.data))

    def run_pipeline(self, *args):
        """Returns (exit code, steps that did something, console text)."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = runner.main(["run", str(self.config), *args])
        text = err.getvalue()
        ran = [s for s in ("ocr", "extract", "index", "publish") if f"[{s}] done" in text]
        return code, ran, text

    def assert_published(self):
        expected = {}
        for parent, _, files in os.walk(self.root / "output", followlinks=True):
            for f in files:
                p = Path(parent) / f
                expected[str(p.relative_to(self.root / "output"))] = p.read_bytes()
        published = snapshot(self.published)
        self.assertIn(b"index-apple.html", published.pop("index.html"))
        self.assertIn(b"https://example.org/", published.pop("pdf-viewer.html"))
        expected.pop("pdf-viewer.html")  # A local version, see home.py.
        for icon in home.ICONS:
            self.assertEqual(published.pop(icon), (home.SITE / icon).read_bytes())
        self.assertEqual(expected, published)

    def texts(self):
        return sorted(snapshot(self.root / "text"))

    def test_first_run_and_then_nothing_to_do(self):
        code, ran, text = self.run_pipeline()
        self.assertEqual((code, ran), (0, ["ocr", "extract", "index", "publish"]), text)
        self.assertEqual(self.texts(), sorted(n + ".html" for n in self.names))
        self.assertIn("Files with almost no text: 1 of 4", text)
        self.assert_published()
        self.assertTrue((self.published / "pdf/apple/sub/B.PDF").is_file())
        page = (self.published / "index-apple.html").read_text()
        self.assertNotIn("@@", page)
        self.assertIn('const page_title = "T \\u003c1>";', page)
        # Title, description and heading are in the HTML itself, for search engines; texts are escaped.
        self.assertIn("<title>T &lt;1&gt;</title>", page)
        self.assertIn('<meta name="description" content="Full-text search of 4 PDF documents at L.">', page)
        self.assertIn('<h1>Search of <a href="https://example.org/" target="_blank" rel="noopener noreferrer">L</a> PDF documents</h1>', page)
        self.assertIn("const file_count = 4;", page)
        self.assertIn("const search_elsewhere = null;", page)
        self.assertIn('const source_url = "https://example.org/";', page)

        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*") if p.is_file() and "logs" not in p.parts}
        code, ran, _ = self.run_pipeline()
        self.assertEqual((code, ran), (0, []))
        for p, t in before.items():
            if p.name not in ("acquire.json", "lock"):
                self.assertEqual(p.stat().st_mtime_ns, t, p)

    def test_changed_pages_do_not_rebuild_the_index(self):
        message = "only the pages are updated"
        entry = self.root / "index/pagefind-entry.json"
        self.assertNotIn(message, self.run_pipeline()[2])
        built = entry.stat().st_mtime_ns
        self.data["steps"]["index"]["site"]["title"] = "Another title"
        self.write_config()
        code, ran, text = self.run_pipeline()
        self.assertEqual((code, ran), (0, ["index", "publish"]), text)
        self.assertIn(message, text)
        self.assertEqual(entry.stat().st_mtime_ns, built)
        self.assertIn("Another title", (self.published / "index-apple.html").read_text())
        self.assert_published()
        self.assertEqual(self.run_pipeline()[1], [])

        # A changed template
        site = self.dir / "templates"
        shutil.copytree(index_step.SITE, site)
        with open(site / "index.html", "a") as f:
            f.write("<!-- changed -->")
        with mock.patch.object(index_step, "SITE", site):
            self.assertIn(message, self.run_pipeline()[2])
            self.assertIn("<!-- changed -->", (self.published / "index-apple.html").read_text())
            self.assertEqual(entry.stat().st_mtime_ns, built)

            # These do need a new index: a missing one, and other text.
            entry.unlink()
            code, _, text = self.run_pipeline()
            self.assertEqual(code, 0, text)
            self.assertNotIn(message, text)
            make_pdf(self.source / "a.pdf", "completely different " * 10)
            built = entry.stat().st_mtime_ns
            code, _, text = self.run_pipeline()
            self.assertEqual(code, 0, text)
            self.assertNotIn(message, text)
            self.assertNotEqual(entry.stat().st_mtime_ns, built)
            self.assert_published()

    def test_quiet_run_prints_nothing(self):
        self.assertEqual(self.run_pipeline("--quiet"), (0, [], ""))

    def test_add_change_delete(self):
        self.run_pipeline()
        make_pdf(self.source / "new/d.pdf", "brand new " * 10)
        make_pdf(self.source / "a.pdf", "completely different " * 10)
        (self.source / "sub/B.PDF").unlink()
        code, ran, text = self.run_pipeline()
        self.assertEqual((code, ran), (0, ["extract", "index", "publish"]), text)
        self.assertIn("added: 1, changed: 1, deleted: 1", text)
        self.assertIn("completely different", (self.root / "text/a.pdf.html").read_text())
        self.assertNotIn("sub/B.PDF.html", self.texts())
        self.assertIn("new/d.pdf.html", self.texts())
        self.assert_published()
        self.assertEqual(self.run_pipeline()[1], [])

    def test_too_many_deletions_change_nothing(self):
        self.run_pipeline()
        before = snapshot(self.root / "input")
        (self.source / "a.pdf").unlink()
        (self.source / "sub/B.PDF").unlink()
        for _ in range(2):
            code, ran, text = self.run_pipeline()
            self.assertEqual((code, ran), (1, []))
            self.assertIn("max_delete", text)
            self.assertEqual(snapshot(self.root / "input"), before)

    def test_source_unavailable(self):
        self.run_pipeline()
        self.source.rename(self.dir / "gone")
        code, ran, _ = self.run_pipeline()
        self.assertEqual((code, ran), (1, []))
        self.assert_published()

    def test_corrupt_pdf(self):
        (self.source / "bad.pdf").write_bytes(b"this is not a PDF")
        code, ran, text = self.run_pipeline()
        self.assertEqual(code, runner.SOME_FILES_FAILED)
        self.assertEqual(ran[-1], "publish")
        self.assertIn("bad.pdf", text)
        self.assertNotIn("bad.pdf.html", self.texts())
        self.assertEqual(self.run_pipeline()[:2], (0, []))
        self.assertEqual(self.run_pipeline("--retry-failed")[0], runner.SOME_FILES_FAILED)
        make_pdf(self.source / "bad.pdf", "repaired " * 20)
        self.assertEqual(self.run_pipeline()[0], 0)
        self.assertIn("bad.pdf.html", self.texts())
        self.assert_published()

    def test_too_many_failures_stop_every_run(self):
        for i in range(4):
            (self.source / f"bad{i}.pdf").write_bytes(b"nope")
        for _ in range(2):
            code, ran, text = self.run_pipeline()
            self.assertEqual(code, 1)
            self.assertNotIn("index", ran)
            self.assertIn("max_failed_percent", text)
        self.assertFalse(self.published.exists())

    def test_crash_in_each_step_then_run_again(self):
        self.run_pipeline()
        real = Step.save_state
        for step in ("extract", "index", "publish"):
            with self.subTest(step):
                make_pdf(self.source / "a.pdf", f"text before crash in {step} " * 5)

                def crash(this, **data):
                    if this.name == step:
                        raise RuntimeError("simulated crash")
                    real(this, **data)

                with mock.patch.object(Step, "save_state", crash):
                    self.assertEqual(self.run_pipeline()[0], 1)
                self.assertEqual(self.run_pipeline()[0], 0)
                self.assertIn(step, (self.published / "pdf/apple/a.pdf").exists() and
                              (self.root / "text/a.pdf.html").read_text())
                self.assert_published()
                self.assertEqual(self.run_pipeline()[1], [])

    def test_sigterm_during_extraction_then_run_again(self):
        for i in range(60):
            make_pdf(self.source / f"many/{i}.pdf", f"number {i} " * 20)
        p = subprocess.Popen([sys.executable, str(REPO / "pipeline.py"), "run", str(self.config)],
                             stderr=subprocess.PIPE, text=True)
        while p.poll() is None and not list(self.root.glob("text/**/*.html")):
            time.sleep(0.01)
        p.send_signal(signal.SIGTERM)
        self.assertIn("interrupted", p.communicate(timeout=30)[1])
        self.assertEqual(p.returncode, runner.INTERRUPTED)
        files = json.loads((self.root / ".state/extract.json").read_text())["files"]
        self.assertLess(len(files), 64)
        self.assertFalse([r for r in files.values() if "error" in r])
        self.assertEqual(self.run_pipeline()[0], 0)
        self.assertEqual(len(self.texts()), 64)
        self.assert_published()

    def test_timeout(self):
        self.data["steps"]["extract"].update(timeout_seconds=0.001, max_failed_percent=100)
        self.write_config()
        code, _, text = self.run_pipeline("--until", "extract")
        self.assertEqual(code, runner.SOME_FILES_FAILED)
        self.assertIn("took longer", text)

    def test_missing_output_is_rebuilt(self):
        self.run_pipeline()
        shutil.rmtree(self.root / "index")
        (self.root / "text/a.pdf.html").unlink()
        code, ran, _ = self.run_pipeline()
        self.assertEqual(code, 0)
        self.assertIn("index", ran)
        self.assertIn("a.pdf.html", self.texts())
        self.assert_published()

    def test_force_index_uploads_nothing_new(self):
        self.run_pipeline()
        before = {p: p.stat().st_mtime_ns for p in self.published.rglob("*") if p.is_file()}
        contents = snapshot(self.published)
        self.assertEqual(self.run_pipeline("--force", "index")[0], 0)
        self.assertEqual(snapshot(self.published), contents)
        self.assertEqual(before.keys(), {p for p in self.published.rglob("*") if p.is_file()})

    def test_only_from_until(self):
        self.assertEqual(self.run_pipeline("--until", "extract")[1], ["ocr", "extract"])
        self.assertEqual(self.run_pipeline("--only", "index")[1], ["index"])
        self.assertEqual(self.run_pipeline("--from", "index")[1], ["publish"])

    def test_dry_run_changes_nothing(self):
        self.run_pipeline()
        make_pdf(self.source / "new.pdf", "new")
        before = snapshot(self.dir)
        code, _, text = self.run_pipeline("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("added: 1", text)
        self.assertEqual(snapshot(self.dir), before)

    def test_real_folder_in_place_of_link_is_kept(self):
        (self.root / "output/index/apple").mkdir(parents=True)
        (self.root / "output/index/apple/mine").write_text("x")
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 1)
        self.assertIn("should be a link", text)
        self.assertTrue((self.root / "output/index/apple/mine").exists())

    def test_replaced_index_files_do_not_count_as_deletions(self):
        self.data["steps"]["publish"]["max_delete"] = 0
        self.write_config()
        self.assertEqual(self.run_pipeline()[0], 0)
        index = self.published / "index/apple"
        before = {p.name for p in index.rglob("*.pf_*")}
        for name in self.names[:3]:
            make_pdf(self.source / name, f"other text in {name} " * 10)
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertGreater(len(before - {p.name for p in index.rglob("*.pf_*")}), 2)
        self.assert_published()
        # Anything else in the folder of the index does count.
        (index / "other").write_text("someone else's")
        make_pdf(self.source / "a.pdf", "changed again " * 10)
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 1)
        self.assertIn("would delete 1", text)
        self.assertTrue((index / "other").exists())

    def test_publish_deletion_limit(self):
        self.data["steps"]["publish"]["max_delete"] = 1
        self.write_config()
        for i in range(2):
            (self.published / "pdf/apple").mkdir(parents=True, exist_ok=True)
            (self.published / f"pdf/apple/other{i}").write_text("someone else's")
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 1)
        self.assertIn("would delete 2", text)
        self.assertEqual(len(snapshot(self.published)), 2)

    def run_in_terminal(self, *args):
        """Runs the pipeline with stderr connected to a terminal. Returns (exit code, text)."""
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
        p = subprocess.Popen([sys.executable, str(REPO / "pipeline.py"), "run", str(self.config), *args],
                             stderr=slave)
        os.close(slave)
        text = b""
        with contextlib.suppress(OSError):  # Linux reports the end of a terminal as an error.
            while True:
                data = os.read(master, 65536)
                if not data:
                    break
                text += data
        os.close(master)
        return p.wait(), text.decode()

    def test_progress_bar(self):
        (self.source / "bad.pdf").write_bytes(b"nope")
        code, text = self.run_in_terminal()
        self.assertEqual(code, runner.SOME_FILES_FAILED, text)
        for expected in ("Downloading [", "Converting [", "5 of 5 files", "1/4 files [", "4/4 clean up ["):
            self.assertIn(expected, text)
        for line in text.replace("\x1b[K", "").replace("\r", "\n").split("\n"):
            self.assertLess(len(line), 100 if "[#" in line or "[-" in line else 1000)
        # A message starts on an empty line, not behind the bar.
        self.assertIn("\r\x1b[KCannot extract text from bad.pdf", text)
        self.assert_published()
        log = max((self.root / "logs").iterdir()).read_text()
        self.assertNotIn("\x1b", log)
        self.assertNotIn('"stats"', log)

        self.assertNotIn("\x1b", self.run_in_terminal("--force", "publish", "--quiet")[1])

    def test_publish_error_is_readable_with_progress_bar(self):
        self.run_pipeline("--until", "index")
        self.published.parent.mkdir()
        self.published.parent.chmod(0o500)
        self.addCleanup(self.published.parent.chmod, 0o700)
        code, text = self.run_in_terminal()
        self.assertEqual(code, 1)
        self.assertIn("permission denied", text)
        self.assertNotIn('{"time"', text)

    def test_lock(self):
        (self.root / ".state").mkdir(parents=True)
        with open(self.root / ".state/lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.run_pipeline()[0], runner.ALREADY_RUNNING)

    def test_command_source_and_status(self):
        self.data["steps"]["acquire"] = {"type": "command", "command": f'cp -pr "{self.source}/." "$INPUT_DIR"'}
        self.write_config()
        self.assertEqual(self.run_pipeline()[0], 0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(runner.main(["status", str(self.config), "--files"]), 0)
        self.assertIn("no text: sub/blank.pdf", out.getvalue())
        self.assertIn("up to date", out.getvalue())
        self.assertNotIn("IN PROGRESS", out.getvalue())
        self.assertNotIn("NOT DONE", out.getvalue())

        (self.root / "text/a.pdf.html").unlink()
        with open(self.root / ".state/lock") as lock, contextlib.redirect_stdout(out):
            fcntl.flock(lock, fcntl.LOCK_EX)
            runner.main(["status", str(self.config)])
        self.assertIn("IN PROGRESS", out.getvalue())
        self.assertIn("NOT DONE", out.getvalue())


class ConfigTest(unittest.TestCase):
    def load(self, change):
        data = load_config(EXAMPLES / "bitsavers-pdf-apple.yaml").as_dict()
        change(data)
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
            yaml.safe_dump(data, f)
            f.flush()
            return load_config(f.name)

    def test_the_examples_are_valid(self):
        for folder in (REPO / "examples").iterdir():
            files = index_files(folder)
            self.assertTrue(files)
            for path in files:
                check_conflicts(path, load_config(path))

    def test_bad_destinations(self):
        for bad in ("cloudflare:", "cloudflare:/", "cloudflare:bucket/..", "/", "//", "relative/path"):
            with self.subTest(bad), self.assertRaises(ConfigError):
                self.load(lambda d: d["steps"]["publish"].update(destination=bad))

    def test_double_slash_is_cleaned(self):
        cfg = self.load(lambda d: d["steps"]["publish"].update(destination="cloudflare:bucket//pdf-apple"))
        self.assertEqual(cfg.steps["publish"]["destination"], "cloudflare:bucket/pdf-apple")

    def test_mistakes(self):
        for change in (lambda d: d["steps"]["extract"].update(wrokers=3),
                       lambda d: d["steps"]["extract"].update(workers="3"),
                       lambda d: d["steps"]["extract"].update(workers=0),
                       lambda d: d["steps"].pop("ocr"),
                       lambda d: d["steps"]["acquire"].pop("source"),
                       lambda d: d["steps"]["ocr"].update(type="magic"),
                       lambda d: d["steps"]["index"].update(files_path="index/x"),
                       lambda d: d["steps"]["index"].update(files_path="pdf"),
                       lambda d: d["steps"]["index"].update(short_name="a/b"),
                       lambda d: d["steps"]["index"].update(short_name=""),
                       lambda d: d["steps"]["index"]["site"]["search_elsewhere"].update(url="https://example.org"),
                       lambda d: d["steps"]["index"]["site"]["search_elsewhere"].pop("text"),
                       lambda d: d.update(root="relative"),
                       lambda d: d.update(name="..")):
            with self.assertRaises(ConfigError):
                self.load(change)


if __name__ == "__main__":
    unittest.main()

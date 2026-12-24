"""Tests of the shared defaults, the check for conflicts, and run-all."""
import contextlib
import http.client
import io
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from xml.etree import ElementTree
from unittest import mock

import yaml

from indexer import home, runner, serve
from indexer.config import check_conflicts, load_config
from indexer.errors import ConfigError
from tests.test_pipeline import PAGEFIND, make_pdf


class ManyIndexesTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.configs = self.dir / "configs"
        self.configs.mkdir()
        self.defaults = {
            "root": str(self.dir / "indices/{name}"),
            "steps": {
                "acquire": {"type": "rsync", "include": ["*.pdf"], "max_delete": 7},
                "ocr": {"type": "none"},
                "extract": {"type": "pdf_to_html", "workers": 2},
                "index": {"type": "pagefind", "binary": PAGEFIND, "site": {"title": "Shared title"}},
                "publish": {"type": "rclone"},
            },
        }
        self.write("defaults", self.defaults)
        for name in ("one", "two"):
            make_pdf(self.dir / "source" / name / f"{name}.pdf", f"words of {name} " * 10)
            self.write(name, self.index(name))

    def index(self, name, files_path=None, short_name=None, **publish):
        return {"name": name, "steps": {
            "acquire": {"source": f"{self.dir}/source/{name}/"},
            "index": {"files_path": files_path or f"pdf/{name}", "short_name": short_name or name,
                      "site": {"source_label": "L", "source_url": "https://example.org"}},
            "publish": {"destination": f"{self.dir}/site", **publish}}}

    def write(self, name, data):
        (self.configs / f"{name}.yaml").write_text(yaml.safe_dump(data))

    def command(self, *args):
        """Returns (exit code, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = runner.main([str(a) for a in args])
        return code, out.getvalue(), err.getvalue()

    def test_defaults_are_combined_and_overridden(self):
        data = self.index("one", transfers=3)
        data["steps"]["acquire"]["include"] = ["*.txt"]
        self.write("one", data)
        cfg = load_config(self.configs / "one.yaml")
        self.assertEqual(cfg.root, self.dir / "indices/one")
        self.assertEqual(cfg.steps["acquire"]["max_delete"], 7)
        self.assertEqual(cfg.steps["acquire"]["include"], ["*.txt"])
        self.assertEqual(cfg.steps["publish"]["transfers"], 3)
        self.assertEqual(cfg.steps["index"]["site"]["title"], "Shared title")

    def test_other_step_type_ignores_the_defaults_of_that_step(self):
        data = self.index("one")
        data["steps"]["acquire"] = {"type": "command", "command": "true"}
        self.write("one", data)
        self.assertEqual(load_config(self.configs / "one.yaml").steps["acquire"],
                         {"type": "command", "command": "true"})

    def test_name_is_not_allowed_in_defaults(self):
        self.write("defaults", {**self.defaults, "name": "x"})
        with self.assertRaises(ConfigError):
            load_config(self.configs / "one.yaml")

    def test_show_prints_a_complete_configuration(self):
        code, out, _ = self.command("show", self.configs / "one.yaml")
        self.assertEqual(code, 0)
        alone = self.dir / "alone.yaml"
        alone.write_text(out)
        self.assertEqual(load_config(alone).as_dict(), load_config(self.configs / "one.yaml").as_dict())

    def test_conflicts(self):
        site = f"{self.dir}/site"
        cases = {
            "name": {**self.index("two"), "name": "one", "root": str(self.dir / "elsewhere")},
            "root": {**self.index("two"), "root": str(self.dir / "indices/one")},
            "root inside": {**self.index("two"), "root": str(self.dir / "indices/one/sub")},
            "published folder: same files": self.index("two", files_path="pdf/one"),
            "published folder: files inside": self.index("two", files_path="pdf/one/sub"),
            "published folder: same short name": self.index("two", short_name="one"),
            "published folder: site inside": self.index("two", destination=f"{site}/pdf/one"),
        }
        for label, data in cases.items():
            self.write("two", data)
            for name in ("one", "two"):
                with self.subTest(label, name=name):
                    code, _, err = self.command("run", self.configs / f"{name}.yaml")
                    self.assertEqual(code, runner.BAD_CONFIG)
                    self.assertIn(label.split()[0], err)
        self.assertFalse((self.dir / "indices").exists())

    def test_similar_destinations_are_no_conflict(self):
        for other in ({"files_path": "pdf/one-more", "destination": "r:bucket"},
                      {"files_path": "pdf/one", "short_name": "one", "destination": "other:bucket"},
                      {"files_path": "pdf/one", "short_name": "one", "destination": "r:bucket2"},
                      {"files_path": "pdf/one", "short_name": "one", "destination": "r:bucket/folder"}):
            self.write("one", self.index("one", destination="r:bucket"))
            self.write("two", self.index("two", **other))
            check_conflicts(self.configs / "one.yaml", load_config(self.configs / "one.yaml"))

    def test_broken_file_does_not_stop_the_others(self):
        (self.configs / "broken.yaml").write_text("name: [")
        self.assertEqual(self.command("run", self.configs / "one.yaml", "--until", "ocr")[0], 0)
        code, _, err = self.command("run-all", self.configs)
        self.assertEqual(code, runner.FAILED)
        self.assertIn("broken.yaml: CONFIGURATION ERROR", err)
        for name in ("one", "two"):
            self.assertTrue((self.dir / f"site/pdf/{name}/{name}.pdf").is_file())

    def test_indexes_at_one_destination_leave_each_other_alone(self):
        def files():
            return {str(p.relative_to(self.dir / "site")): p.read_bytes()
                    for p in (self.dir / "site").rglob("*") if p.is_file()}

        (self.dir / "site/pdf/unrelated").mkdir(parents=True)
        (self.dir / "site/robots.txt").write_text("someone else's")
        (self.dir / "site/pdf/unrelated/x.pdf").write_text("x")
        self.assertEqual(self.command("run", self.configs / "one.yaml")[0], 0)
        only_one = files()
        self.assertEqual(self.command("run", self.configs / "two.yaml")[0], 0)
        both = files()
        for name, content in only_one.items():
            if name not in ("index.html", "pdf-viewer.html"):  # These list all indexes.
                self.assertEqual(both[name], content, name)
        for name in ("index-one.html", "index-two.html", "pdf-viewer.html", "pdf/one/one.pdf", "pdf/two/two.pdf",
                     "index/one/pagefind-entry.json", "index/two/pagefind-entry.json"):
            self.assertIn(name, both)

        # A change in "one", with a file deleted, touches only files of "one".
        make_pdf(self.dir / "source/one/new.pdf", "entirely new " * 10)
        (self.dir / "source/one/one.pdf").unlink()
        self.assertEqual(self.command("run", self.configs / "one.yaml")[0], 0)
        after = files()
        changed = {n for n in both.keys() | after.keys() if both.get(n) != after.get(n)}
        self.assertTrue({"pdf/one/one.pdf", "pdf/one/new.pdf"} <= changed)
        for name in changed:
            self.assertTrue(name.startswith(("pdf/one/", "index/one/")) or name in ("index-one.html", "index.html"), name)

    def test_home_page_lists_the_published_indexes(self):
        page = self.dir / "site/index.html"
        self.command("run", self.configs / "one.yaml")
        self.command("run", self.configs / "two.yaml", "--until", "index")
        self.assertIn('<a href="index-one.html">', page.read_text())
        self.assertNotIn("index-two.html", page.read_text())
        self.command("run", self.configs / "two.yaml")
        text = page.read_text()
        self.assertIn('<a href="index-one.html">', text)
        self.assertIn('<a href="index-two.html">', text)
        self.assertIn('title="1 of them are searchable; the others have no text">1</td>', text)
        self.assertNotIn("@@", text)

        # Other indexes that only check for work do not change it, and "home" restores it.
        page.write_text("damaged")
        self.assertEqual(self.command("home", self.configs, "--preview", self.dir / "preview")[0], 0)
        self.assertEqual((self.dir / "preview/index.html").read_text(), text)
        self.assertEqual(page.read_text(), "damaged")
        self.assertEqual(self.command("home", self.configs)[0], 0)
        self.assertEqual(page.read_text(), text)

    def test_home_description_names_the_largest_indexes_that_fit(self):
        indices = [{"label": f"Index number {n}", "file_count": n} for n in range(1, 21)]
        text = home.home_description({"source_label": "Example.org"}, indices)
        self.assertLessEqual(len(text), home.DESCRIPTION_LENGTH)
        self.assertTrue(text.startswith("Full-text search of 210 PDF documents from Example.org: Index number 20, Index number 19,"), text)
        self.assertRegex(text, r" and \d+ more\.$")
        short = home.home_description({"source_label": ""}, indices[:2])
        self.assertEqual(short, "Full-text search of 3 PDF documents: Index number 2, Index number 1.")

    def test_names_and_descriptions_need_no_new_index(self):
        self.command("run", self.configs / "one.yaml")
        page = self.dir / "site/index.html"
        self.assertIn('<a href="index-one.html">L</a></td><td class="number"', page.read_text())  # no "About" column
        path = self.configs / "one.yaml"
        data = yaml.safe_load(path.read_text())
        data["steps"]["index"]["site"].update(name="One", description="The <first>")
        path.write_text(yaml.safe_dump(data))
        code, out, err = self.command("run", path)
        self.assertEqual(code, 0, err)
        # The search page shows the description to search engines, so it is written again, but Pagefind does not run.
        self.assertIn("only the pages are updated", out + err)
        search_page = (self.dir / "site/index-one.html").read_text()
        self.assertIn('<meta name="description" content="Full-text search of 1 PDF documents at L: The &lt;first&gt;.">', search_page)
        self.assertIn("<title>One – Shared title</title>", search_page)
        self.assertEqual(self.command("home", self.configs)[0], 0)
        self.assertIn('<th>About</th>', page.read_text())
        self.assertIn('<a href="index-one.html">One</a></td><td>The &lt;first&gt;</td>', page.read_text())

    def test_folder_is_suggested(self):
        def ask(*answers, terminal=True, places=self.dir):
            with mock.patch("sys.stdin.isatty", return_value=terminal), mock.patch("pathlib.Path.cwd", return_value=places), \
                    mock.patch.object(runner, "PROJECT", places), mock.patch("builtins.input", side_effect=answers) as asked, \
                    mock.patch.object(runner, "_run", return_value=0) as ran:
                code, out, err = self.command("run-all")
            return code, sorted(call.args[0].name for call in ran.call_args_list), [c.args[0] for c in asked.call_args_list], out + err

        (self.dir / "other").mkdir()
        (self.dir / "other/compose.yaml").write_text("services: {}")  # of another program
        question = "Do you want to run for folder 'configs'? [Y/n] "
        self.assertEqual(ask("y")[:3], (0, ["one", "two"], [question]))
        self.assertEqual(ask("")[:3], (0, ["one", "two"], [question]))
        self.assertEqual(ask("what", "YES")[:3], (0, ["one", "two"], [question] * 2))
        self.assertEqual(ask("n")[:2], (0, []))
        self.assertEqual(ask(EOFError)[:2], (0, []))
        self.assertEqual(ask(KeyboardInterrupt)[:2], (130, []))
        code, ran, asked, text = ask(terminal=False)
        self.assertEqual((code, ran, asked), (2, [], []))
        self.assertIn("run-all configs", text)
        self.assertEqual(ask(places=self.dir / "source")[:3], (2, [], []))

        shutil.copytree(self.configs, self.dir / "a-configs")
        (self.dir / "a-configs/two.yaml").unlink()
        code, ran, asked, text = ask("0", "3", "x", "1")
        self.assertEqual((code, ran, len(asked)), (0, ["one"], 4))
        self.assertIn("  1. a-configs\n  2. configs\n", text)
        self.assertEqual(ask("2")[1], ["one", "two"])
        self.assertEqual(ask("q")[:2], (0, []))

    def test_serve_local(self):
        self.assertEqual(self.command("serve-local", self.configs, "--port", 0)[0], 1)  # nothing has been built yet
        self.command("run", self.configs / "one.yaml")
        self.command("run", self.configs / "two.yaml", "--until", "index")  # not published
        server = serve.make_server(self.configs, "127.0.0.1", 0)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def get(path, method="GET"):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            self.addCleanup(connection.close)
            connection.request(method, path)
            response = connection.getresponse()
            return response.status, response.read()

        status, page = get("/")
        self.assertEqual(status, 200)
        self.assertIn(b'<a href="index-one.html">', page)
        self.assertIn(b'<a href="index-two.html">', page)
        self.assertEqual(get("/index.html?x=1"), (200, page))
        self.assertEqual(get("/", "HEAD"), (200, b""))
        for name in ("index-two.html", "index/two/pagefind-entry.json", "pdf/two/two.pdf"):
            self.assertEqual(get(f"/{name}?query=x"), (200, (self.dir / "indices/two/output" / name).read_bytes()), name)
        self.assertEqual(get("/pdf/two/%74wo.pdf")[0], 200)
        self.assertIn(b'"files_path": "pdf/two"', get("/pdf-viewer.html")[1])
        self.assertEqual(get("/robots.txt")[0], 404)  # not set
        self.assertEqual(get("/favicon.ico"), (200, (home.SITE / "favicon.ico").read_bytes()))
        with contextlib.redirect_stderr(io.StringIO()):
            for path in ("/pdf/two/", "/pdf/two", "/pdf/two/none.pdf", "/pdf/two/../../../one.yaml", "/pdf/two/%2e%2e/%2e%2e/x",
                         "//etc/passwd", "/one.yaml", "/%00", "/how.html"):
                self.assertEqual(get(path)[0], 404, path)
            busy = self.command("serve-local", self.configs, "--port", server.server_port)
        self.assertEqual(busy[0], 1)
        self.assertIn("Cannot start the web server", busy[2])

    def test_shared_pages(self):
        self.defaults["home"] = {"title": "All <of> it", "how_page": "about.html", "robots_txt": "robots.txt"}
        (self.configs / "robots.txt").write_text("User-agent: *")
        self.write("defaults", self.defaults)
        self.assertEqual(self.command("run", self.configs / "one.yaml")[0], runner.BAD_CONFIG)  # No about.html
        (self.configs / "about.html").write_text("my text")
        self.assertEqual(self.command("run-all", self.configs)[0], 0)
        self.assertEqual((self.dir / "site/how.html").read_text(), "my text")
        self.assertEqual((self.dir / "site/robots.txt").read_text(), "User-agent: *")
        self.assertFalse((self.dir / "site/sitemap.xml").exists())  # no site_url
        self.assertNotIn("canonical", (self.dir / "site/index.html").read_text())
        self.assertNotIn("canonical", (self.dir / "site/index-one.html").read_text())

        self.defaults["home"]["site_url"] = "https://example.org/docs"  # "/" is added
        self.write("defaults", self.defaults)
        self.assertEqual(self.command("home", self.configs)[0], 0)
        root = ElementTree.parse(self.dir / "site/sitemap.xml").getroot()
        found = [(url[0].text, url[1].text) for url in root]
        today = time.strftime("%Y-%m-%d")
        self.assertEqual(found, [(f"https://example.org/docs/{page}", today)
                                 for page in ("", "index-one.html", "index-two.html", "how.html")])
        # The canonical address tells search engines that "/" and "/index.html" are one page.
        self.assertIn('<link rel="canonical" href="https://example.org/docs/">', (self.dir / "site/index.html").read_text())
        self.assertEqual(self.command("run-all", self.configs)[0], 0)
        self.assertIn('<link rel="canonical" href="https://example.org/docs/index-one.html">',
                      (self.dir / "site/index-one.html").read_text())
        for wrong in ("example.org", "ftp://example.org", "https://"):
            self.defaults["home"]["site_url"] = wrong
            self.write("defaults", self.defaults)
            self.assertEqual(self.command("home", self.configs)[0], 1, wrong)
        for icon in home.ICONS:
            self.assertEqual((self.dir / "site" / icon).read_bytes(), (home.SITE / icon).read_bytes())
        home_page = (self.dir / "site/index.html").read_text()
        # Title, description and heading are in the HTML itself, for search engines; texts are escaped.
        self.assertIn("<title>All &lt;of&gt; it</title>", home_page)
        self.assertIn('<meta name="description" content="Full-text search of 2 PDF documents: L, L.">', home_page)
        self.assertIn("<h1 id=\"heading\">All &lt;of&gt; it</h1>", home_page)
        # The links to the search pages are in the HTML itself too.
        self.assertIn('<a href="index-one.html">L</a>', home_page)
        self.assertIn('<a href="index-two.html">L</a>', home_page)
        self.assertIn('<p><a href="how.html">How it works</a></p>', home_page)
        self.assertNotIn("@@", home_page)
        self.assertIn('const how_page = "how.html";', (self.dir / "site/index-one.html").read_text())
        viewer = (self.dir / "site/pdf-viewer.html").read_text()
        for name in ("one", "two"):
            self.assertIn(f'{{"files_path": "pdf/{name}", "index_path": "index/{name}", "source_url": "https://example.org"}}', viewer)

    def test_changed_shared_pages_are_published(self):
        self.assertEqual(self.command("run-all", self.configs)[0], 0)
        self.defaults["home"] = {"robots_txt": "robots.txt"}
        self.write("defaults", self.defaults)
        (self.configs / "robots.txt").write_text("User-agent: *")
        page = self.dir / "site/index-one.html"
        before = page.stat().st_mtime_ns
        code, _, err = self.command("run-all", self.configs)
        self.assertEqual(code, 0, err)
        self.assertIn("Uploaded the pages shared by all indexes", err)
        self.assertEqual((self.dir / "site/robots.txt").read_text(), "User-agent: *")
        self.assertEqual(page.stat().st_mtime_ns, before)  # nothing else was uploaded
        self.assertNotIn("[publish] done", self.command("run-all", self.configs)[2])

    def test_home_page_failure_is_retried(self):
        with mock.patch("indexer.home.write_pages", side_effect=OSError("simulated")):
            self.assertEqual(self.command("run", self.configs / "one.yaml")[0], runner.FAILED)
        self.assertEqual(self.command("run", self.configs / "one.yaml")[0], 0)
        self.assertTrue((self.dir / "site/index.html").is_file())

    def test_other_files_in_output_are_not_published(self):
        (self.dir / "indices/one/output").mkdir(parents=True)
        (self.dir / "indices/one/output/notes.html").write_text("private")
        self.assertEqual(self.command("run", self.configs / "one.yaml")[0], 0)
        self.assertFalse((self.dir / "site/notes.html").exists())

    def test_run_all(self):
        self.assertEqual(self.command("run-all", self.configs, "--until", "extract")[0], 0)
        self.assertFalse((self.dir / "site").exists())
        code, _, err = self.command("run-all", self.configs)
        self.assertEqual(code, 0)
        self.assertIn("2 of 2", err)
        self.assertEqual(self.command("run-all", self.configs, "--quiet"), (0, "", ""))

        shutil.rmtree(self.dir / "source/one")
        make_pdf(self.dir / "source/two/new.pdf", "new words " * 10)
        code, _, err = self.command("run-all", self.configs, "--quiet")
        self.assertEqual(code, runner.FAILED)
        self.assertIn("one.yaml: FAILED", err)
        self.assertTrue((self.dir / "site/pdf/two/new.pdf").is_file())

    def test_interrupt_stops_run_all(self):
        with mock.patch("indexer.steps.acquire.Acquire.run", side_effect=KeyboardInterrupt) as run:
            code, _, err = self.command("run-all", self.configs)
        self.assertEqual(code, runner.INTERRUPTED)
        self.assertEqual(run.call_count, 1)
        self.assertIn("1 of 2", err)

    def test_run_all_without_indexes(self):
        for folder in (self.dir / "source", self.dir / "missing"):
            self.assertEqual(self.command("run-all", folder)[0], runner.BAD_CONFIG)


if __name__ == "__main__":
    unittest.main()

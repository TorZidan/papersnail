"""Tests of on-demand processing: PDFs are deleted after use, and those at archive.org are not hosted.

archive.org is replaced by a fake. Nothing is sent to the real one.
"""
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

from indexer import archive_org, runner
from indexer.config import load_config
from indexer.errors import ConfigError
from tests.test_pipeline import PAGEFIND, make_pdf


class FakeArchive:
    def __init__(self):
        # identifier -> (title, file name, md5). There are more, so that losing one is not an incomplete listing.
        self.items = {f"filler_{i}_{i + 1}": (f"filler :: {i}", "f.pdf", "") for i in range(20)}
        self.searchable = {}  # identifier -> [file]
        self.pdfs = {}  # (identifier, name) -> content
        self.metadata_down = self.listing_down = self.download_down = False

    def add(self, pdf: Path, title: str, file_name=None, md5=None):
        content = pdf.read_bytes()
        identifier = f"it_{len(self.items)}_{len(content)}"
        self.items[identifier] = (title, file_name or pdf.name, md5 or hashlib.md5(content).hexdigest())
        return identifier

    def add_searchable(self, identifier, pdf: Path):
        name = self.items[identifier][1].rsplit(".", 1)[0] + "_text.pdf"
        content = pdf.read_bytes()
        self.searchable[identifier] = [{"name": name, "md5": hashlib.md5(content).hexdigest(), "size": str(len(content))}]
        self.pdfs[identifier, name] = content
        return f"{identifier}/{name}"

    def download(self, item, file, target):
        if self.download_down:
            raise OSError("simulated: not available")
        target.write_bytes(self.pdfs[item, file["name"]])

    def get_json(self, url):
        if "/metadata/" in url:
            if self.metadata_down:
                raise OSError("simulated: not available")
            item = self.items.get(url.rsplit("/", 1)[1])
            return {"files": [{"name": item[1], "md5": item[2]}] + self.searchable.get(url.rsplit("/", 1)[1], [])} if item else {}
        if self.listing_down:
            raise OSError("simulated: not available")
        return {"items": [{"identifier": i, "title": v[0]} for i, v in self.items.items()]}


class DownloadTest(unittest.TestCase):
    def test_download_is_retried_and_checked(self):
        file = {"name": "a b.pdf", "md5": hashlib.md5(b"good").hexdigest()}
        answers = [OSError("simulated"), io.BytesIO(b"damaged"), io.BytesIO(b"good")]
        with tempfile.TemporaryDirectory() as folder, mock.patch("time.sleep"), \
                mock.patch("urllib.request.urlopen", side_effect=answers) as urlopen:
            archive_org.download("item", file, Path(folder) / "x")
            self.assertEqual((Path(folder) / "x").read_bytes(), b"good")
            self.assertEqual(urlopen.call_args[0][0], "https://archive.org/download/item/a%20b.pdf")
            urlopen.side_effect = [io.BytesIO(b"damaged") for _ in range(3)]
            with self.assertRaises(OSError):
                archive_org.download("item", file, Path(folder) / "x")


class OnDemandTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.source, self.root, self.site = self.dir / "source", self.dir / "idx", self.dir / "site"
        self.archive = FakeArchive()
        for patch in (mock.patch.object(archive_org, "_get_json", self.archive.get_json),
                      mock.patch.object(archive_org, "download", self.archive.download),
                      mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.dir / "cache")})):
            patch.start()
            self.addCleanup(patch.stop)
        names = ["plain.pdf", "sub/odd +#1 [x].pdf", "sub/moved_file.pdf", "sub/lookalike.pdf", "ours.PDF", "big.pdf"]
        for name in names:
            # Padding: files of at most 10 kB are never matched by size alone.
            make_pdf(self.source / name, f"special words of {name} " * 5)
            with open(self.source / name, "ab") as f:
                f.write(b"\n%" + b"x" * (12000 + 100 * len(name) + names.index(name)))
        with open(self.source / "big.pdf", "ab") as f:
            f.write(b"\n%" + b"y" * 200000)
        add, src = self.archive.add, self.source
        self.plain = add(src / "plain.pdf", "acme :: plain")
        self.odd = add(src / "sub/odd +#1 [x].pdf", "acme :: sub :: odd +#1 [x]", "odd 1 x.pdf")
        self.moved = add(src / "sub/moved_file.pdf", "acme :: elsewhere :: Old Name", "Old_Name.pdf")
        add(src / "sub/lookalike.pdf", "other :: thing", md5="0" * 32)
        add(src / "big.pdf", "acme :: big")
        self.data = {
            "name": "test", "root": str(self.root),
            "steps": {
                "acquire": {"type": "rsync_list", "source": f"{self.source}/", "include": ["*.[pP][dD][fF]"],
                            "max_delete": 1},
                "locate": {"type": "archive_org", "collection": "c", "path_prefix": "acme", "host_larger_than_mb": 0.1},
                "ocr": {"type": "none"},
                "extract": {"type": "pdf_to_html_on_demand", "workers": 2, "batch_gb": 0.00003, "min_free_gb": 0,
                            "max_failed_percent": 50},
                "index": {"type": "pagefind", "binary": PAGEFIND, "short_name": "acme", "files_path": "pdf/acme",
                          "site": {"title": "T", "source_label": "L", "source_url": "https://example.org/"}},
                "publish": {"type": "rclone", "destination": str(self.site)},
            },
        }
        self.write_config()

    def write_config(self):
        (self.dir / "configs").mkdir(exist_ok=True)
        self.config = self.dir / "configs/c.yaml"
        self.config.write_text(yaml.safe_dump(self.data))

    def run_pipeline(self, *args):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = runner.main(["run", str(self.config), *args])
        text = err.getvalue()
        return code, re.findall(r"\[(\w+)\] done", text), text

    def files(self, folder: Path):
        return {str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file()}

    def local(self):
        return self.files(self.root / "input")

    def hosted(self):
        return self.files(self.site / "pdf/acme")

    def locations(self):
        return json.loads((self.site / "index/acme/locations.json").read_text())

    OURS = {"sub/lookalike.pdf", "ours.PDF", "big.pdf"}

    def expire_listing(self):
        for p in (self.dir / "cache").rglob("*.json"):
            os.utime(p, (0, 0))

    def test_only_files_missing_at_the_archive_are_kept_and_hosted(self):
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.local(), self.OURS)
        self.assertEqual(self.hosted(), self.OURS)
        self.assertEqual(self.locations(), {"plain.pdf": self.plain, "sub/odd +#1 [x].pdf": f"{self.odd}/odd 1 x.pdf",
                                            "sub/moved_file.pdf": f"{self.moved}/Old_Name.pdf"})
        self.assertEqual(len(self.files(self.root / "text")), 6)
        self.assertIn(f'content="{self.plain}/plain.pdf"', (self.root / "text/plain.pdf.html").read_text())
        self.assertNotIn("archive[content]", (self.root / "text/ours.PDF.html").read_text())
        self.assertIn("Indexed 6 of 6", text)
        self.assertIn("const file_count = 6;", (self.site / "index-acme.html").read_text())

        code, ran, text = self.run_pipeline()
        self.assertEqual((code, ran), (0, ["acquire"]), text)

    def test_exclude(self):
        make_pdf(self.source / "other/b.pdf", "words " * 20)
        self.run_pipeline("--only", "acquire")
        listed = lambda: set(json.loads((self.root / ".state/acquire.json").read_text())["files"])
        before = listed()
        self.assertIn("other/b.pdf", before)
        self.data["steps"]["acquire"]["exclude"] = ["/other/"]
        self.write_config()
        self.assertEqual(self.run_pipeline("--only", "acquire")[0], 0)
        self.assertEqual(listed(), {n for n in before if not n.startswith("other/")})
        self.data["steps"]["acquire"]["exclude"] = [1]
        self.write_config()
        self.assertEqual(self.run_pipeline("--only", "acquire")[0], 2)

    def test_read_only_folder_at_the_source(self):
        folder = next(p.parent for p in self.source.rglob("*.pdf") if p.parent != self.source)
        folder.chmod(0o555)
        self.addCleanup(folder.chmod, 0o755)
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertEqual([p for p in self.root.rglob("*") if p.is_dir() and not p.stat().st_mode & 0o200], [])

    def test_status(self):
        self.run_pipeline()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            runner.main(["status", str(self.config)])
        self.assertIn("At archive.org: 3, hosted by us: 3, using archive.org's OCR: 0", out.getvalue())
        self.assertIn("locate", out.getvalue())

    def test_file_appears_at_the_archive_and_disappears_again(self):
        self.run_pipeline()
        item = self.archive.add(self.source / "ours.PDF", "acme :: ours")
        self.assertEqual(self.run_pipeline()[1], ["acquire"])  # The listing is still fresh.
        self.expire_listing()
        code, ran, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertEqual(ran, ["acquire", "locate", "extract", "index", "publish"])
        self.assertNotIn("Downloading 1", text)
        self.assertEqual(self.local(), self.OURS - {"ours.PDF"})
        self.assertEqual(self.hosted(), self.OURS - {"ours.PDF"})
        self.assertEqual(self.locations()["ours.PDF"], item)

        del self.archive.items[item]
        self.expire_listing()
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.local(), self.OURS)
        self.assertEqual(self.hosted(), self.OURS)
        self.assertNotIn("ours.PDF", self.locations())
        self.assertNotIn("archive[content]", (self.root / "text/ours.PDF.html").read_text())
        self.assertEqual(self.run_pipeline()[1], ["acquire"])

    def test_add_change_and_delete_at_the_source(self):
        self.run_pipeline()
        make_pdf(self.source / "new/n.pdf", "brand new " * 9)
        make_pdf(self.source / "plain.pdf", "rewritten " * 9)  # No longer the version that the Archive has.
        (self.source / "ours.PDF").unlink()
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertIn("added: 1, changed: 1, deleted: 1", text)
        expected = (self.OURS - {"ours.PDF"}) | {"new/n.pdf", "plain.pdf"}
        self.assertEqual((self.local(), self.hosted()), (expected, expected))
        self.assertIn("rewritten", (self.root / "text/plain.pdf.html").read_text())
        self.assertFalse((self.root / "text/ours.PDF.html").exists())

    def test_too_many_deletions_change_nothing(self):
        self.run_pipeline()
        for name in ("ours.PDF", "big.pdf"):
            (self.source / name).unlink()
        for _ in range(2):
            code, _, text = self.run_pipeline()
            self.assertEqual(code, 1)
            self.assertIn("max_delete", text)
        self.assertEqual(self.local(), self.OURS)

    def test_switching_from_the_simple_modules_and_back(self):
        new = self.data["steps"]
        simple = {**new, "acquire": {**new["acquire"], "type": "rsync"}, "extract": {"type": "pdf_to_html"}}
        del simple["locate"]
        self.data["steps"] = simple
        self.write_config()
        self.assertEqual(self.run_pipeline()[0], 0)
        self.assertEqual(len(self.hosted()), 6)

        self.data["steps"] = {**new, "publish": {**new["publish"], "delete_old_files": False}}
        self.write_config()
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertNotIn("Downloading 6", text)  # They were there already.
        self.assertEqual(self.local(), self.OURS)
        self.assertEqual(len(self.hosted()), 6)  # Kept, because of delete_old_files.
        self.data["steps"] = new
        self.write_config()
        self.assertEqual(self.run_pipeline("--force", "publish")[0], 0)
        self.assertEqual(self.hosted(), self.OURS)

        self.data["steps"] = simple
        self.write_config()
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertEqual((len(self.local()), len(self.hosted())), (6, 6))
        self.assertNotIn("archive[content]", (self.root / "text/plain.pdf.html").read_text())
        self.assertFalse((self.site / "index/acme/locations.json").exists())

    def add_scan(self, name, pages_at_archive=1, recognized="recognized words " * 10, padding=12345):
        """A PDF without text, for which the Archive has a searchable version. Returns the location of that."""
        make_pdf(self.source / name, "")
        with open(self.source / name, "ab") as f:
            f.write(b"\n%" + b"z" * padding)
        item = self.archive.add(self.source / name, "acme :: " + name.rsplit(".", 1)[0])
        other = self.dir / "searchable.pdf"
        make_pdf(other, recognized)
        if pages_at_archive > 1:
            import fitz
            with fitz.open(other) as doc:
                doc.new_page()
                other.write_bytes(doc.tobytes())
        return item, self.archive.add_searchable(item, other)

    def text(self, name):
        return (self.root / "text" / (name + ".html")).read_text()

    def test_searchable_version_is_used_for_files_without_text(self):
        _, location = self.add_scan("scan.pdf")
        _, large = self.add_scan("large_scan.pdf", padding=150000)  # The searchable version is small.
        self.archive.add_searchable(self.plain, self.source / "ours.PDF")  # Not needed: the file has text.
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertIn("archive.org's OCR: 2", text)
        self.assertIn("Files with almost no text: 0 of 8", text)
        self.assertIn("recognized words", self.text("scan.pdf"))
        self.assertIn("<title>scan.pdf</title>", self.text("scan.pdf"))
        self.assertIn(f'content="{location}"', self.text("scan.pdf"))
        self.assertIn("special words of plain", self.text("plain.pdf"))
        self.assertEqual({n: self.locations()[n] for n in ("scan.pdf", "large_scan.pdf", "plain.pdf")},
                         {"scan.pdf": location, "large_scan.pdf": large, "plain.pdf": self.plain})
        self.assertEqual((self.local(), self.hosted()), (self.OURS, self.OURS))
        self.assertEqual(self.run_pipeline()[1], ["acquire"])

    def test_searchable_version_that_is_no_better(self):
        self.add_scan("other_pages.pdf", pages_at_archive=2)
        self.add_scan("still_empty.pdf", recognized="")
        item, _ = self.add_scan("none.pdf")
        del self.archive.searchable[item]
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertIn("archive.org's OCR: 0", text)
        self.assertNotIn("recognized", self.text("other_pages.pdf"))
        for name in ("other_pages.pdf", "still_empty.pdf", "none.pdf"):
            self.assertNotIn("_text.pdf", self.locations()[name])
            self.assertNotIn(name, self.local())
        self.assertEqual(self.run_pipeline()[1], ["acquire"])

    def test_searchable_version_is_tried_again_after_a_failure(self):
        _, location = self.add_scan("scan.pdf")
        self.archive.download_down = True
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.locations()["scan.pdf"], location.split("/")[0])  # The version without text.
        self.archive.download_down = False
        self.assertEqual(self.run_pipeline()[0], 0)
        self.assertEqual(self.locations()["scan.pdf"], location)
        self.assertEqual(self.run_pipeline()[1], ["acquire"])

    def test_switching_ocr_off_and_on(self):
        _, location = self.add_scan("scan.pdf")
        for use in (True, False, True):
            self.data["steps"]["locate"]["use_ocr"] = use
            self.write_config()
            code, _, text = self.run_pipeline()
            self.assertEqual(code, 0, text)
            self.assertEqual(self.locations()["scan.pdf"], location if use else location.split("/")[0])
            self.assertEqual("recognized words" in self.text("scan.pdf"), use)
            self.assertEqual(self.run_pipeline()[1], ["acquire"])

    def test_archive_unavailable_for_checks(self):
        self.archive.metadata_down = True
        self.run_pipeline("--until", "locate")
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.hosted(), self.OURS | {"sub/odd +#1 [x].pdf", "sub/moved_file.pdf"})
        self.archive.metadata_down = False
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertEqual((self.local(), self.hosted()), (self.OURS, self.OURS))

    def test_listing_unavailable_or_incomplete(self):
        self.archive.listing_down = True
        code, ran, text = self.run_pipeline()
        self.assertEqual((code, ran), (1, ["acquire"]), text)
        self.archive.listing_down = False
        self.run_pipeline()
        items = dict(self.archive.items)
        for change in ("down", "incomplete"):
            self.archive.listing_down = change == "down"
            self.archive.items = dict(list(items.items())[:2])
            self.expire_listing()
            code, _, text = self.run_pipeline()
            self.assertEqual(code, 0, text)
            self.assertIn("Keeping the previous listing", text)
            self.assertEqual(self.local(), self.OURS)

    def test_interrupted_and_crashed_runs_continue(self):
        from indexer.steps.extract_on_demand import ExtractOnDemand
        for method in ("_process", "_delete_pdfs"):
            with self.subTest(method):
                shutil.rmtree(self.root, ignore_errors=True)
                real, calls = getattr(ExtractOnDemand, method), []

                def crash(this, *args):
                    calls.append(1)
                    if len(calls) == 3:
                        raise KeyboardInterrupt
                    return real(this, *args)

                with mock.patch.object(ExtractOnDemand, method, crash):
                    self.assertEqual(self.run_pipeline()[0], runner.INTERRUPTED)
                code, _, text = self.run_pipeline()
                self.assertEqual(code, 0, text)
                self.assertEqual((self.local(), self.hosted()), (self.OURS, self.OURS))
                self.assertEqual(len(self.files(self.root / "text")), 6)
                self.assertEqual(self.run_pipeline()[1], ["acquire"])

    def test_lost_files_are_replaced(self):
        self.run_pipeline()
        (self.root / "input/ours.PDF").unlink()
        (self.root / "text/plain.pdf.html").unlink()
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertIn("2 file(s) to download", text)
        self.assertEqual((self.local(), self.hosted()), (self.OURS, self.OURS))
        self.assertIn("archive[content]", (self.root / "text/plain.pdf.html").read_text())

    def test_corrupt_pdf(self):
        (self.source / "bad.pdf").write_bytes(b"not a PDF")
        code, _, text = self.run_pipeline()
        self.assertEqual(code, runner.SOME_FILES_FAILED, text)
        self.assertIn("bad.pdf", self.hosted())
        self.assertEqual(self.run_pipeline()[:2], (0, ["acquire"]))
        self.assertEqual(self.run_pipeline("--retry-failed")[0], runner.SOME_FILES_FAILED)

    def test_not_enough_space(self):
        self.data["steps"]["extract"]["min_free_gb"] = 10 ** 9
        self.write_config()
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 1)
        self.assertIn("Not enough disk space", text)

    def test_source_changes_between_listing_and_download(self):
        self.run_pipeline("--until", "locate")
        self.assertIn("Run the step 'ocr' first", self.run_pipeline("--only", "extract")[2])
        self.run_pipeline("--only", "ocr")
        (self.source / "ours.PDF").unlink()
        code, _, text = self.run_pipeline("--only", "extract")
        self.assertIn(code, (1, runner.SOME_FILES_FAILED), text)
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.hosted(), self.OURS - {"ours.PDF"})

    def test_everything_is_at_the_archive(self):
        for name in self.OURS:
            (self.source / name).unlink()
        code, _, text = self.run_pipeline()
        self.assertEqual(code, 0, text)
        self.assertEqual((self.local(), self.hosted()), (set(), set()))
        self.assertEqual(self.run_pipeline()[1], ["acquire"])

    def test_without_locate_all_files_are_hosted(self):
        del self.data["steps"]["locate"]
        self.write_config()
        self.assertEqual(self.run_pipeline()[0], 0)
        self.assertEqual(len(self.hosted()), 6)

    def test_dry_run_changes_nothing(self):
        self.run_pipeline("--until", "index")
        (self.source / "ours.PDF").unlink()
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*") if p.is_file() and p.name != "lock"}
        code, _, text = self.run_pipeline("--dry-run")
        self.assertEqual(code, 0, text)
        self.assertIn("deleted: 1", text)
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in before})

    def test_types_that_do_not_fit_together(self):
        for step, kind in (("acquire", "rsync"), ("extract", "pdf_to_html")):
            data = json.loads(json.dumps(self.data))
            settings = data["steps"][step]
            settings["type"] = kind
            for key in ("batch_gb", "min_free_gb"):
                settings.pop(key, None)
            self.config.write_text(yaml.safe_dump(data))
            with self.assertRaisesRegex(ConfigError, "need each other"):
                load_config(self.config)


if __name__ == "__main__":
    unittest.main()

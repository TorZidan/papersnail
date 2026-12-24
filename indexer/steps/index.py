import json
import os
import shutil
import time
from pathlib import Path

from .. import home
from ..errors import StepError
from ..state import digest, ensure_link, file_digest, fill_template, link_ok, scan, write_if_changed
from .base import Step

SITE = Path(__file__).resolve().parents[2] / "site"
TEMPLATES = ["index.html", "pdf-viewer.html"]
BUNDLE_VERSION = 1  # Increase this if a change in _build_bundle needs all indexes to be rebuilt.


class Index(Step):
    """Builds the Pagefind bundle in index/, and assembles output/."""
    name = "index"

    def _links(self):
        def up(path):
            return "../" * len(Path(path).parts)

        return {self.cfg.output / self.cfg.index_path: up(self.cfg.index_path) + "index",
                self.cfg.output / self.cfg.files_path: up(self.cfg.files_path) + "ocr"}

    def _signature(self, files):
        binary = Path(self.settings["binary"])
        if not binary.is_file():
            raise StepError(f"Pagefind is not at {binary}")
        # The name and the description are also in the search page, for search engines: changing them only writes
        # the pages again, as they are not part of _bundle_signature.
        return digest([self.settings, self.cfg.home, files, self._locations(), scan(self.cfg.text), file_digest(binary),
                       [file_digest(SITE / page) for page in TEMPLATES], file_digest(Path(__file__))])

    def _bundle_signature(self):
        """Everything that Pagefind's index depends on. If only the pages change, it does not have to be rebuilt."""
        return digest([BUNDLE_VERSION, file_digest(Path(self.settings["binary"])), self.settings["language"],
                       self.cfg.on_demand, self._locations(), scan(self.cfg.text)])

    def pending(self):
        if self.forced:
            return "forced"
        state = self.load_state()
        if not state:
            return "first run"
        outputs = [self.cfg.index / "pagefind-entry.json"] + [self.cfg.output / self.cfg.page, self.cfg.output / "pdf-viewer.html"]
        if not all(p.is_file() for p in outputs) or not all(link_ok(*item) for item in self._links().items()):
            return "some of the output is missing"
        if state["signature"] != self._signature(self.source_files()):
            return "the text, files, pages or settings have changed"
        return None

    def run(self):
        files = self.source_files()
        signature = self._signature(files)
        state = self.load_state()
        files_hash = digest(files)
        # The date on the page is that of the last change. A date of the last check would change
        # the page, and upload it, on every run.
        date = state.get("date") if state.get("files_hash") == files_hash else None
        date = date or time.strftime("%Y-%m-%d")

        # Links first: if they cannot be made, the old index stays.
        for link, target in self._links().items():
            try:
                ensure_link(link, target)
            except FileExistsError as e:
                raise StepError(str(e))
        bundle = self._bundle_signature()
        if not self.forced and state.get("bundle") == bundle and (self.cfg.index / "pagefind-entry.json").is_file():
            pages = state["pages"]
            self.log.info("The text has not changed, so only the pages are updated")
        else:
            pages = self._build_bundle()
        self._write_pages(files, date)
        self.save_state(signature=signature, bundle=bundle, files_hash=files_hash, date=date, pages=pages, files=len(files))
        self.log.info("Indexed %d of %d files; the others have no text", pages, len(files))

    def _locations(self) -> dict:
        """The files at archive.org, as {path: "item/file name"}, or only "item" if the file name is the same."""
        if not self.cfg.on_demand:
            return {}
        result = {}
        for name, record in self.ctx.store.load("extract").get("files", {}).items():
            if record.get("archive"):
                item, _, file_name = record["archive"].partition("/")
                result[name] = item if file_name == name.rsplit("/", 1)[-1] else record["archive"]
        return result

    def _build_bundle(self) -> int:
        new, old = self.cfg.root / "index.new", self.cfg.root / "index.old"
        for folder in (new, old):
            shutil.rmtree(folder, ignore_errors=True)
        # Pagefind does not delete old files, so it always starts with an empty folder.
        self.execute([self.settings["binary"], "--site", str(self.cfg.text), "--output-path", str(new),
                      "--force-language", self.settings["language"], "--quiet"])
        try:
            entry = json.loads((new / "pagefind-entry.json").read_text(encoding="utf-8"))
            pages = sum(language["page_count"] for language in entry["languages"].values())
        except (OSError, ValueError, KeyError) as e:
            raise StepError(f"Pagefind did not produce a usable index: {e!r}")
        if pages == 0:
            raise StepError("Pagefind indexed no pages")
        if self.cfg.on_demand:
            # For links to the viewer that do not say where the file is. Search results do.
            (new / "locations.json").write_text(json.dumps(self._locations(), sort_keys=True), encoding="ascii")
        if self.cfg.index.exists():
            os.rename(self.cfg.index, old)
        os.rename(new, self.cfg.index)
        shutil.rmtree(old, ignore_errors=True)
        return pages

    def _write_pages(self, files, date):
        site = self.settings["site"]
        values = {
            "PAGE_TITLE": site["title"],
            "SOURCE_LABEL": site["source_label"],
            "SOURCE_URL": site["source_url"],
            "INDEX_PATH": self.cfg.index_path,
            "FILES_PATH": self.cfg.files_path,
            "FILE_COUNT": len(files),
            "FILES_SIZE_MB": round(sum(size for size, _ in files.values()) / 1048576),
            "INDEX_SIZE_MB": round(sum(size for size, _ in scan(self.cfg.index).values()) / 1048576),
            "LAST_CHANGE_DATE": date,
            "SEARCH_ELSEWHERE": site["search_elsewhere"] or None,
            "HOME_SOURCE_LABEL": self.cfg.home["source_label"],
            "HOW_PAGE": "how.html" if self.cfg.home["how_page"] else "",
        }
        about = f": {site['description']}" if site["description"] else ""
        description = f"Full-text search of {len(files):,} PDF documents at {site['source_label']}{about}."
        # Each search page has its own title, such as "Apple – Search of Bitsavers PDF Documents", for search results.
        title = f"{site['name']} – {site['title']}" if site["name"] else site["title"]
        markup = home.head_markup(title, description, site["source_label"], site["source_url"],
                                  self.cfg.home["site_url"], self.cfg.page)
        write_if_changed(self.cfg.output / self.cfg.page, fill_template(SITE / "index.html", values, markup))
        # Only for trying out output/ locally. The published one knows all indexes: see home.py.
        write_if_changed(self.cfg.output / "pdf-viewer.html", home.viewer_page(
            [{"files_path": self.cfg.files_path, "index_path": self.cfg.index_path, "source_url": site["source_url"]}]))

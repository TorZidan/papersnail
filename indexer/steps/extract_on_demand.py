import hashlib
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .. import archive_org
from ..errors import StepError
from ..pdf_to_html import set_location
from ..state import scan
from .extract import FEW_CHARS, Extract, extractor_version

RETRY = "retry"  # Stored in place of a location that could not be checked.


class ExtractOnDemand(Extract):
    """Type 'pdf_to_html_on_demand': downloads PDFs in batches, extracts their text, and deletes them.

    Only the PDFs that we have to host stay in input/. If a PDF has no text, but archive.org has made a searchable
    version of it, then that one is used. The record of each file has:
        source   size and date at the source
        located  what the step "locate" said, when "archive" was decided
        archive  "item/file name" at archive.org, or None if we host the file
        ocr      only for files without text of their own: whether the searchable version at archive.org is used
    """

    def __init__(self, ctx):
        super().__init__(ctx)
        self.use_ocr = self.cfg.steps["locate"].get("use_ocr", False)

    def _plan(self):
        sources = self.source_files()
        if not sources:
            raise StepError("The list of source files is missing. Run the step 'acquire' first.")
        located = self.ctx.store.load("locate").get("files", {}) if self.cfg.steps["locate"]["type"] != "none" else {}
        state, texts, local = self.load_state(), scan(self.cfg.text), scan(self.cfg.input)
        old = {} if self.forced or state.get("version") != extractor_version() else state.get("files", {})

        plan = Plan()
        for name, source in sources.items():
            record, location = old.get(name), located.get(name)
            plan.located[name] = location
            if record and (record["source"] != source or "archive" not in record
                           or ("error" in record and self.ctx.retry_failed)
                           or (record.get("ocr") and (not self.use_ocr or (location and record["located"] != location)))
                           or ("error" not in record and name + ".html" not in texts)):
                record = None
            if record and record["located"] != location:
                if location and location["verify"]:
                    plan.todo.append(name)  # Needs the PDF, to calculate its checksum.
                else:
                    plan.relocate.append(name)
            if not record:
                plan.todo.append(name)
                continue
            plan.records[name] = record
            if self._needs_ocr(record, location):
                plan.todo.append(name)
            hosted = (_plain_location(name, location) if name in plan.relocate else record["archive"]) is None
            if hosted and name not in plan.todo and local.get(name, [None])[0] != source[0]:
                plan.todo.append(name)
        plan.todo = sorted(set(plan.todo))
        plan.orphans = sorted(set(texts) - {n + ".html" for n in sources if "error" not in plan.records.get(n, {})})
        plan.surplus = [n for n in local if n.lower().endswith(".pdf") and not self._keep(n, plan)]
        return sources, plan

    def _needs_ocr(self, record, location) -> bool:
        """Whether to look for a searchable version. If that fails, "ocr" is not set, so the next run tries again."""
        return bool(self.use_ocr and location and "ocr" not in record and "error" not in record
                    and record["chars"] < FEW_CHARS)

    @staticmethod
    def _keep(name, plan) -> bool:
        if name in plan.todo:
            return True
        if name in plan.relocate:
            return _plain_location(name, plan.located[name]) is None
        return name in plan.records and plan.records[name]["archive"] is None

    def pending(self):
        _, plan = self._plan()
        if plan.todo or plan.relocate or plan.orphans or plan.surplus:
            return (f"{len(plan.todo)} file(s) to download and process, {len(plan.relocate)} with a new location, "
                    f"{len(plan.surplus)} local PDF(s) and {len(plan.orphans)} text file(s) to delete")
        return None

    def run(self):
        if not self.cfg.ocr.is_symlink():
            raise StepError(f"{self.cfg.ocr} is missing. Run the step 'ocr' first.")
        sources, plan = self._plan()
        for folder in (self.cfg.text, self.cfg.input):
            folder.mkdir(parents=True, exist_ok=True)
        records, errors = plan.records, 0

        for name in plan.relocate:
            location = plan.located[name]
            records[name].update(located=location, archive=_plain_location(name, location))
            self._mark(name, records[name])
        self._save(records)
        self._delete_pdfs(plan.surplus)  # First, to make space.

        done = 0
        for batch in self._batches(plan.todo, sources):
            available = self._download(batch, sources)
            errors += len(batch) - len(available)
            errors += self._process(available, sources, plan, done)
            done += len(batch)
            # The state is saved now. After a crash before this line, the next run deletes the files.
            self._delete_pdfs([n for n in available if records[n]["archive"] is not None])
            if len(plan.todo) > len(batch):
                self.log.info("%d of %d files done", done, len(plan.todo))

        for name in plan.orphans:
            self._remove(name)
        for folder in (self.cfg.text, self.cfg.input):
            self._remove_empty_folders(folder)
        self.ctx.failed_files += errors
        hosted = [n for n, r in records.items() if r["archive"] is None]
        few = sum(1 for r in records.values() if r.get("chars", FEW_CHARS) < FEW_CHARS)
        self.log.info("Processed: %d, failed: %d. Files with almost no text: %d of %d", done - errors, errors, few,
                      len(sources))
        if self.use_ocr:
            self.log.info("Files that are searchable thanks to archive.org's OCR: %d",
                          sum(1 for r in records.values() if r.get("ocr")))
        self.log.info("At archive.org: %d files. To host: %d files, %.2f GB", len(records) - len(hosted), len(hosted),
                      sum(sources[n][0] for n in hosted) / 1e9)

    def _batches(self, names, sources):
        batch, total, limit = [], 0, self.settings["batch_gb"] * 1e9
        for name in names:
            if batch and total + sources[name][0] > limit:
                yield batch
                batch, total = [], 0
            batch.append(name)
            total += sources[name][0]
        if batch:
            yield batch

    def _download(self, names, sources) -> list:
        """Returns the names of the files that are now complete in input/."""
        def missing():
            local = scan(self.cfg.input)
            return [n for n in names if local.get(n, [None])[0] != sources[n][0]]

        wanted = missing()
        if wanted:
            needed = sum(sources[n][0] for n in wanted)
            free = shutil.disk_usage(self.cfg.input).free - self.settings["min_free_gb"] * 1e9
            if needed > free:
                raise StepError(f"Not enough disk space: the next {len(wanted)} file(s) need {needed / 1e9:.1f} GB, and "
                                f"min_free_gb ({self.settings['min_free_gb']}) has to stay free")
            self.log.info("Downloading %d file(s), %.2f GB", len(wanted), needed / 1e9)
            temp, listing = self.cfg.state / "rsync-tmp", self.cfg.state / "rsync-files"
            shutil.rmtree(temp, ignore_errors=True)
            temp.mkdir(parents=True)
            # Each name ends with a NUL byte, also the last one, or rsync may reject or skip that one.
            listing.write_bytes(b"".join(n.encode("utf-8", "surrogateescape") + b"\0" for n in wanted))
            source = self.cfg.steps["acquire"]["source"].rstrip("/") + "/"
            # --chmod: the source can have read-only folders, from which we could not delete files.
            command = ["rsync", "-a", "--chmod=Du+w", "--timeout=600", "--from0", f"--files-from={listing}", f"--temp-dir={temp}",
                       source, f"{self.cfg.input}/"]
            # 23 and 24: some files could not be copied, such as when they were just renamed.
            if self.progress.enabled:
                self.rsync_with_progress(command, ok=(0, 23, 24))
            else:
                self.execute(command, ok=(0, 23, 24))
            shutil.rmtree(temp, ignore_errors=True)
            listing.unlink()
            wanted = missing()
            if len(wanted) == len(names):
                raise StepError(f"None of {len(names)} file(s) could be downloaded, such as {names[0]}")
            for name in wanted:
                self.log.warning("Could not download %s. The next run tries again.", name)
        return [n for n in names if n not in set(wanted)]

    def _process(self, names, sources, plan, before) -> int:
        """Extracts the text, and decides about the location. Returns the number of failures."""
        failed, saved, total = 0, time.monotonic(), len(plan.todo)
        pool = ThreadPoolExecutor(self.settings["workers"])
        try:
            futures = {pool.submit(self._one, n, sources[n], plan): n for n in names}
            for done, future in enumerate(as_completed(futures), before + 1):
                name = futures[future]
                is_new = name not in plan.records
                record = plan.records[name] = future.result()
                if "error" in record:
                    self._remove(name + ".html")
                    if is_new:
                        failed += 1
                        self.log.warning("Cannot extract text from %s: %s", name, record["error"])
                self.progress.update("Processing", done / total, f"{done} of {total} files")
                if time.monotonic() - saved > 10:
                    self._save(plan.records)
                    saved = time.monotonic()
        finally:
            self.progress.clear()
            pool.shutdown(wait=True, cancel_futures=True)
            self._save(plan.records)
        return failed

    def _one(self, name, source, plan) -> dict:
        record = dict(plan.records.get(name) or {"source": source, **self._convert(name)})
        location = plan.located[name]
        record["located"], record["archive"] = location, _plain_location(name, location)
        needs_ocr = self._needs_ocr(record, location)
        if location and (needs_ocr or (location["verify"] and not location.get("large"))):
            try:
                found = archive_org.find(location["items"], _md5(self.cfg.input / name))
                record["archive"] = found.location if found and not location.get("large") else None
                if needs_ocr:
                    record["ocr"] = bool(found and found.searchable) and self._take_searchable(name, record, found)
            except (OSError, ValueError) as e:
                self.log.warning("Cannot check %s at archive.org. The next run tries again: %s", name, e)
                if location["verify"]:
                    record["located"], record["archive"] = RETRY, None
        self._mark(name, record)
        return record

    def _take_searchable(self, name, record, found) -> bool:
        """Uses the version of a PDF in which archive.org has recognized the text. Returns False if it is no better."""
        if int(found.searchable.get("size") or 0) > self.cfg.steps["locate"]["host_larger_than_mb"] * 1e6:
            return False
        with tempfile.TemporaryDirectory(dir=self.cfg.state) as folder:
            pdf = Path(folder) / "searchable.pdf"
            archive_org.download(found.item, found.searchable, pdf)
            result = self._convert(name, pdf)
        if "error" in result or result["pages"] != record["pages"] or result["chars"] < FEW_CHARS:
            record.update(self._convert(name))  # Puts the text of our own version back.
            return False
        record.update(result, archive=f"{found.item}/{found.searchable['name']}")
        return True

    def _mark(self, name, record):
        if "error" not in record:
            set_location(self.cfg.text / (name + ".html"), record["archive"])

    def _delete_pdfs(self, names):
        for name in names:
            (self.cfg.input / name).unlink()
            self.log.debug("deleted: %s", name)


class Plan:
    def __init__(self):
        self.records = {}   # Files whose text is up to date.
        self.located = {}   # What the step "locate" says about each file.
        self.todo = []      # Files whose PDF is needed.
        self.relocate = []  # Files whose location changes, without needing the PDF.
        self.orphans = []   # Text files to delete.
        self.surplus = []   # PDFs to delete.


def _plain_location(name, location):
    if location is None or location["verify"] or location.get("large"):
        return None
    return f"{location['items'][0]}/{name.rsplit('/', 1)[-1]}"


def _md5(path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from ..errors import StepError
from ..state import scan
from .base import Step

REPO = Path(__file__).resolve().parents[2]
FEW_CHARS = 100  # Below this a PDF has no usable text, and is a candidate for OCR.


def extractor_version() -> int:
    from ..pdf_to_html import EXTRACTOR_VERSION
    return EXTRACTOR_VERSION


class Extract(Step):
    """Converts each new or changed PDF in ocr/ to text/<same path>.html."""
    name = "extract"

    def _plan(self):
        """Returns (sources, still valid records, files to convert, files to remove from text/)."""
        sources = {name: st for name, st in scan(self.cfg.ocr).items() if name.lower().endswith(".pdf")}
        existing = scan(self.cfg.text)
        state = self.load_state()
        old = {} if self.forced or state.get("version") != extractor_version() else state.get("files", {})
        records = {}
        for name, st in sources.items():
            record = old.get(name)
            if not record or record["source"] != st:
                continue
            if "error" in record:
                if not self.ctx.retry_failed:
                    records[name] = record
            elif name + ".html" in existing:
                records[name] = record
        todo = sorted(set(sources) - set(records))
        wanted = {name + ".html" for name in sources if "error" not in records.get(name, {})}
        return sources, records, todo, sorted(set(existing) - wanted)

    def pending(self):
        _, _, todo, orphans = self._plan()
        if todo or orphans:
            return f"{len(todo)} file(s) to convert, {len(orphans)} old text file(s) to remove"
        return None

    def run(self):
        sources, records, todo, orphans = self._plan()
        if not sources:
            raise StepError(f"There are no PDF files in {self.cfg.ocr}")
        self.cfg.text.mkdir(parents=True, exist_ok=True)
        self.log.info("Converting %d file(s)", len(todo))

        self.progress.update("Converting", 0, f"0 of {len(todo)} files")
        pool = ThreadPoolExecutor(self.settings["workers"])
        failed = []
        saved = time.monotonic()
        try:
            futures = {pool.submit(self._convert, name): name for name in todo}
            for done, future in enumerate(as_completed(futures), 1):
                name = futures[future]
                records[name] = {"source": sources[name], **future.result()}
                if "error" in records[name]:
                    failed.append(name)
                    self._remove(name + ".html")
                    self.log.warning("Cannot extract text from %s: %s", name, records[name]["error"])
                self.progress.update("Converting", done / len(todo), f"{done} of {len(todo)} files")
                if time.monotonic() - saved > 10:
                    self._save(records)
                    if not self.progress.enabled:
                        self.log.info("%d of %d converted", done, len(todo))
                    saved = time.monotonic()
        finally:
            self.progress.clear()
            pool.shutdown(wait=True, cancel_futures=True)
            self._save(records)

        for name in orphans:
            self._remove(name)
        self._remove_empty_folders(self.cfg.text)
        self.ctx.failed_files += len(failed)
        few = sum(1 for r in records.values() if r.get("chars", FEW_CHARS) < FEW_CHARS)
        self.log.info("Converted: %d, failed: %d, old text files removed: %d. Files with almost no text: %d of %d",
                      len(todo) - len(failed), len(failed), len(orphans), few, len(sources))

    def verify(self):
        files = self.load_state().get("files", {})
        failed = sum(1 for r in files.values() if "error" in r)
        limit = self.settings["max_failed_percent"]
        if files and 100 * failed / len(files) > limit:
            raise StepError(f"Text extraction failed for {failed} of {len(files)} files, more than "
                            f"max_failed_percent ({limit}). See 'status', and use --retry-failed to try again.")

    def _convert(self, name, pdf=None) -> dict:
        """Extracts the text of a PDF in ocr/, or of `pdf`, which is another version of it."""
        command = [sys.executable, "-m", "indexer.pdf_to_html",
                   str(pdf or self.cfg.ocr / name), str(self.cfg.text / (name + ".html")), Path(name).name]
        try:
            # A separate session, so that Ctrl-C stops the pipeline and not the conversion, which
            # would then be recorded as failed.
            result = subprocess.run(command, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    encoding="utf-8", errors="replace", start_new_session=True,
                                    timeout=self.settings["timeout_seconds"])
        except subprocess.TimeoutExpired:
            return {"error": f"took longer than {self.settings['timeout_seconds']} seconds"}
        message = (result.stderr.strip().splitlines() or ["no message"])[-1]
        if result.returncode == 3:
            raise StepError(message)  # Such as a full disk: not the fault of this PDF.
        if result.returncode != 0:
            return {"error": f"{message} (exit code {result.returncode})"}
        # MuPDF may print warnings to stdout, before our own last line.
        return json.loads(result.stdout.strip().splitlines()[-1])

    def _save(self, records):
        self.save_state(version=extractor_version(), files=records)

    def _remove(self, name):
        try:
            (self.cfg.text / name).unlink()
        except FileNotFoundError:
            pass

    def _remove_empty_folders(self, folder):
        for parent, _, _ in os.walk(folder, topdown=False):
            if Path(parent) != folder and not os.listdir(parent):
                os.rmdir(parent)

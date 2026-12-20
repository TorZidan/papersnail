import json
import tempfile
from pathlib import Path

from .. import home
from ..errors import StepError
from ..progress import duration, size
from ..state import digest, file_digest, scan
from .base import Step

ENTRY = "pagefind-entry.json"
# The names of these come from their contents, so a rebuilt index can replace nearly all of them.
GENERATED = (".pf_index", ".pf_fragment", ".pf_meta", ".pf_filter")
CHECKERS = 32  # Files compared at the same time. Each one takes a request to the server.


class Publish(Step):
    """Uploads output/. DESIGN.md section 5.6 explains the order.

    Other indexes can be at the same destination, so files are deleted only inside the two folders
    that belong to this index, and no command may "sync" the destination itself.
    """
    name = "publish"

    def _local(self) -> dict:
        """The files to publish. Anything else in output/ is ignored."""
        files = {}
        for folder in (self.cfg.files_path, self.cfg.index_path):
            files.update({f"{folder}/{name}": st for name, st in scan(self.cfg.output / folder).items()})
        page = self.cfg.output / self.cfg.page
        if page.is_file():
            files[page.name] = [page.stat().st_size, page.stat().st_mtime_ns]
        return files

    def _signature(self, local):
        return digest([self.settings["destination"], local])

    def pending(self):
        if self.forced:
            return "forced"
        state = self.load_state()
        if not state:
            return f"first upload to {self.settings['destination']}"
        if state["signature"] != self._signature(self._local()):
            return "output/ has changed"
        if state.get("home") != self._home_signature():
            return "the shared pages have changed"
        return None

    def run(self):
        local = self._local()
        signature = self._signature(local)
        state = self.load_state()
        if not self.forced and state.get("signature") == signature and state.get("destination") == self.settings["destination"]:
            # Only the pages shared by all indexes have changed, such as robots.txt.
            self.update_home()
            self.save_state(**{**state, "home": self._home_signature()})
            self.log.info("Uploaded the pages shared by all indexes")
            return
        for name in (self.cfg.page, f"{self.cfg.index_path}/{ENTRY}"):
            if name not in local:
                raise StepError(f"output/{name} is missing, so there is nothing to publish")
        # With on-demand processing, it is possible that all files are at archive.org.
        if not self.cfg.on_demand and not any(name.startswith(self.cfg.files_path + "/") for name in local):
            raise StepError(f"output/{self.cfg.files_path} has no files")
        self._check_deletions(local)

        files, index = self._pair(self.cfg.files_path), self._pair(self.cfg.index_path)
        limit = ["--max-delete", str(self.settings["max_delete"])]
        n_files = sum(name.startswith(self.cfg.files_path + "/") for name in local)
        n_index = sum(name.startswith(self.cfg.index_path + "/") for name in local)
        # New files first, and the files that refer to them last, so that searching works meanwhile.
        self._transfer("1/4 files", n_files, "copy", *files, "--fast-list")
        self._transfer("2/4 index", n_index, "copy", *index, "--fast-list", "--checksum", "--exclude", f"/{ENTRY}")
        # --no-traverse: look up these two files, rather than list everything in the bucket.
        self._transfer("3/4 pages", 2, "copy", str(self.cfg.output), self.settings["destination"], "--no-traverse",
                       "--checksum", "--include", f"/{self.cfg.index_path}/{ENTRY}",
                       "--include", f"/{self.cfg.page}")
        self.update_home()
        home_signature = self._home_signature()
        # Now delete what is gone.
        if self.settings["delete_old_files"]:
            self._transfer("4/4 clean up", n_files, "sync", *files, "--fast-list", *limit)
        self._transfer("4/4 clean up", n_index, "sync", *index, "--fast-list", "--checksum")
        self.save_state(signature=signature, destination=self.settings["destination"], home=home_signature)
        self.log.info("Published %d files to %s, search page: %s", len(local), self.settings["destination"],
                      self.cfg.page)

    def _home_signature(self):
        """The content of the shared pages, as they would be uploaded now."""
        with tempfile.TemporaryDirectory() as folder:
            home.write_pages(self.cfg.folder, self.settings["destination"], Path(folder), self.cfg.name)
            return digest({p.name: file_digest(p) for p in Path(folder).iterdir()})

    def update_home(self):
        """Uploads the pages shared by all indexes, if they have changed."""
        with tempfile.TemporaryDirectory() as folder:
            home.write_pages(self.cfg.folder, self.settings["destination"], Path(folder), self.cfg.name)
            self._rclone("copy", folder, self.settings["destination"], "--checksum", "--no-traverse")

    def preview(self):
        """Used by --dry-run."""
        for folder in (self.cfg.files_path, self.cfg.index_path):
            action = "sync" if folder == self.cfg.index_path or self.settings["delete_old_files"] else "copy"
            result = self._rclone(action, *self._pair(folder), "--fast-list", "--dry-run", "--size-only",
                                  "--stats-one-line")
            for line in result.stderr.splitlines()[-1:]:
                self.log.info("%s: %s", folder, line)

    def _pair(self, folder):
        """The same folder in output/ and at the destination."""
        return f"{self.cfg.output}/{folder}", f"{self.settings['destination']}/{folder}"

    def _check_deletions(self, local):
        remote = set()
        folders = [self.cfg.files_path] if self.settings["delete_old_files"] else []
        for folder in folders + [self.cfg.index_path]:
            # rclone's exit code 3 means that the folder does not exist yet.
            result = self.execute(["rclone", "lsf", "--recursive", "--files-only", "--fast-list",
                                   self._pair(folder)[1]], ok=(0, 3))
            if result.returncode == 0:
                remote.update(f"{folder}/{name}" for name in result.stdout.splitlines())
        gone = [name for name in remote - set(local)
                if not (name.startswith(self.cfg.index_path + "/") and name.endswith(GENERATED))]
        extra, limit = len(gone), self.settings["max_delete"]
        if extra > limit:
            raise StepError(f"Publishing would delete {extra} files, more than max_delete ({limit}). "
                            f"Nothing was uploaded. If this is right, raise max_delete.")

    def _command(self, action, source, destination, *extra):
        # --copy-links: output/ contains links to the PDFs and the index, which rclone skips by default.
        return ["rclone", action, source, destination, "--copy-links",
                "--checkers", str(CHECKERS), "--transfers", str(self.settings["transfers"]), *extra]

    def _rclone(self, *args):
        return self.execute(self._command(*args))

    def _transfer(self, label, count, *args):
        """Runs rclone and shows its progress. `count` is the number of files it has to compare."""
        if not self.progress.enabled:
            self._rclone(*args)
            return

        def on_line(line):
            try:
                message = json.loads(line)
                stats = message.get("stats")
                if not stats:
                    return f"{message.get('level')}: {message.get('object', '')}: {message['msg']}"
                done, total = stats["bytes"], stats["totalBytes"]
                fraction = done / total if total else 0
                details = f"{size(done)} of {size(total)}, {stats['transfers']} of {stats['totalTransfers']} files"
                if not done and not stats["transfers"] and not stats.get("transferring"):
                    # With --check-first, nothing is uploaded until all files are compared.
                    fraction = stats["checks"] / max(count, stats["checks"], 1)
                    details = f"comparing files: {stats['checks']:,} of {max(count, stats['checks']):,}"
                    if stats["totalTransfers"]:
                        details += f", {stats['totalTransfers']:,} to upload"
                elif stats.get("speed"):
                    details += f", {size(stats['speed'])}/s"
                if stats.get("eta"):
                    details += f", {duration(stats['eta'])} left"
            except (ValueError, KeyError, AttributeError):
                return line
            self.progress.update(label, fraction, details)
            return None

        self.progress.update(label, 0, "comparing files")
        # --check-first: the total is known before the first upload, so the bar does not move backwards.
        self.execute_with_progress(
            self._command(*args, "--check-first", "--use-json-log", "--stats", "500ms",
                          "--stats-log-level", "NOTICE"), on_line)

import os
import re
import shutil

from ..errors import StepError
from ..progress import size
from .base import Step


class Acquire(Step):
    """Brings input/ up to date with the source. Always asks the source, as only it knows of changes."""
    name = "acquire"

    def pending(self):
        return f"ask the source for changes ({self.settings['type']})"

    def run(self):
        self.cfg.input.mkdir(parents=True, exist_ok=True)
        if self.settings["type"] == "rsync":
            self._rsync()
        else:
            self.execute(self.settings["command"], shell=True, cwd=self.cfg.input,
                         env={**os.environ, "INPUT_DIR": str(self.cfg.input)})
        self.save_state()

    def preview(self):
        """Used by --dry-run."""
        if self.settings["type"] == "rsync" and self.cfg.input.is_dir():
            self._report(*self._changes(), verb="would be ")

    def _command(self, *extra):
        # Partial downloads go to .state/, so that a killed run leaves none of them in input/.
        command = ["rsync", "-am", "--delete", "--timeout=600", "--out-format=%i %n", *extra, "--include=*/"]
        command += [f"--include={pattern}" for pattern in self.settings["include"]]
        return command + ["--exclude=*", self.settings["source"].rstrip("/") + "/", f"{self.cfg.input}/"]

    def _changes(self):
        added, changed, deleted = [], [], []
        for line in self.execute(self._command("--dry-run")).stdout.splitlines():
            flags, _, name = line.partition(" ")
            if flags == "*deleting":
                if not name.endswith("/"):
                    deleted.append(name.strip())
            elif flags.startswith(">f"):
                (added if "+++" in flags else changed).append(name)
        return added, changed, deleted

    def _transfer(self, command):
        """Runs rsync and shows its progress."""
        def on_line(line):
            #     30,000,000  33%   41.4MB/s    0:00:00 (xfr#1, to-chk=2/4)
            match = re.match(r"\s*([\d,.]+)B?\s+(\d+)%\s+(\S+)\s+(\S+)", line)
            if not match:
                return line
            done, percent, speed, time = match.groups()
            count = int(re.sub(r"\D", "", done))
            self.progress.update("Downloading", int(percent) / 100,
                                 f"{size(count)}, {speed}, {time}")
            return None

        # --no-inc-recursive: the total is known from the start.
        self.execute_with_progress(
            command[:1] + ["--info=progress2", "--no-inc-recursive"] + command[1:], on_line)

    def _report(self, added, changed, deleted, verb=""):
        self.log.info("Files %sadded: %d, changed: %d, deleted: %d", verb, len(added), len(changed), len(deleted))
        for label, names in (("added", added), ("changed", changed), ("deleted", deleted)):
            for name in names:
                self.log.debug("%s: %s", label, name)

    def _rsync(self):
        # Deletions are counted first: --max-delete alone would delete up to the limit, again on every run.
        added, changed, deleted = self._changes()
        limit = self.settings["max_delete"]
        if len(deleted) > limit:
            raise StepError(f"The source no longer has {len(deleted)} files, more than max_delete ({limit}). "
                            f"Nothing was changed. If this is right, raise max_delete.")
        temp = self.cfg.state / "rsync-tmp"
        shutil.rmtree(temp, ignore_errors=True)
        temp.mkdir(parents=True)
        command = self._command(f"--max-delete={limit}", f"--temp-dir={temp}")
        if self.progress.enabled and (added or changed):
            self._transfer(command)
        else:
            self.execute(command)
        shutil.rmtree(temp, ignore_errors=True)
        self._report(added, changed, deleted)

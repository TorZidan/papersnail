import os
import re

from ..errors import StepError
from .acquire import Acquire


class ListSource(Acquire):
    """Type 'rsync_list': records which files the source has, without downloading any of them."""

    def run(self):
        files = self._list()
        added, changed, deleted = self._differences(files)
        limit = self.settings["max_delete"]
        if len(deleted) > limit:
            raise StepError(f"The source no longer has {len(deleted)} files, more than max_delete ({limit}). "
                            f"Nothing was changed. If this is right, raise max_delete.")
        self.save_state(files=files)
        self._report(added, changed, deleted)

    def preview(self):
        self._report(*self._differences(self._list()), verb="would be ")

    def _differences(self, files):
        old = self.load_state().get("files", {})
        return ([n for n in files if n not in old], [n for n in files if n in old and files[n] != old[n]],
                [n for n in old if n not in files])

    def _list(self) -> dict:
        """Returns {relative path: [size, date and time]}."""
        command = ["rsync", "--list-only", "-r", "-8", "--no-human-readable", "--timeout=600"]
        command += [f"--exclude={pattern}" for pattern in self.settings["exclude"]]  # The first match decides.
        command += ["--include=*/"]
        command += [f"--include={pattern}" for pattern in self.settings["include"]]
        command += ["--exclude=*", self.settings["source"].rstrip("/") + "/"]
        files = {}
        # Always the same time zone, so that a change of the computer's does not make all files look new.
        for line in self.execute(command, env={**os.environ, "TZ": "UTC"}).stdout.split("\n"):
            match = re.match(r"-\S+\s+([\d,.]+) (\d{4}/\d\d/\d\d \d\d:\d\d:\d\d) (.+)", line)
            if match:
                # rsync prints unusual characters as \#012
                name = re.sub(r"\\#(\d{3})", lambda m: chr(int(m[1], 8)), match[3])
                files[name] = [int(re.sub(r"\D", "", match[1])), match[2]]
        if not files:
            raise StepError("The source has no files")
        return files

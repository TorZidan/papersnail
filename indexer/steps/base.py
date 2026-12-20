import re
import subprocess
import time

from ..errors import StepError
from ..progress import size
from ..state import scan


class Step:
    """A step of the pipeline.

    pending() says why there is work to do, or returns None. run() does the work, and must
    save the state only once the work is complete.
    """
    name = ""

    def __init__(self, ctx):
        self.ctx = ctx
        self.cfg = ctx.cfg
        self.log = ctx.log
        self.progress = ctx.progress
        self.settings = ctx.cfg.steps[self.name]
        self.forced = self.name in ctx.force

    def pending(self):
        raise NotImplementedError

    def run(self):
        raise NotImplementedError

    def verify(self):
        """Raises StepError if the last outcome is too bad to continue, even with nothing to do."""

    def source_files(self) -> dict:
        """All files of this index, as {relative path: [size, time]}, also those that are not kept locally."""
        if self.cfg.on_demand:
            return self.ctx.store.load("acquire").get("files", {})
        return scan(self.cfg.ocr)

    def load_state(self) -> dict:
        return self.ctx.store.load(self.name)

    def save_state(self, **data):
        data["completed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.ctx.store.save(self.name, data)

    def execute(self, command, ok=(0,), **kwargs) -> subprocess.CompletedProcess:
        """Runs a program, logs what it prints on stderr, and raises StepError if it fails."""
        self.log.debug("Running: %s", " ".join(map(str, command)) if isinstance(command, list) else command)
        try:
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    encoding="utf-8", errors="surrogateescape", **kwargs)
        except OSError as e:
            raise StepError(f"Cannot start {command[0] if isinstance(command, list) else command}: {e}")
        program = command[0] if isinstance(command, list) else command
        if result.returncode not in ok:
            tail = "\n".join((result.stderr or result.stdout).strip().splitlines()[-15:])
            raise StepError(f"{program} failed with exit code {result.returncode}:\n{tail}")
        if result.stderr.strip():
            self.log.debug("%s", result.stderr.strip())
        return result

    def execute_with_progress(self, command, on_line, ok=(0,)):
        """Like execute(), but passes each line the program prints to on_line while it runs.

        on_line returns the text to keep for the log or the error message, or None.
        """
        self.log.debug("Running: %s", " ".join(command))
        kept = []
        try:
            # In text mode a carriage return, with which rsync redraws its progress, also ends a line.
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       encoding="utf-8", errors="surrogateescape")
        except OSError as e:
            raise StepError(f"Cannot start {command[0]}: {e}")
        with process:
            try:
                for line in process.stdout:
                    text = on_line(line.rstrip("\n"))
                    if text and text.strip():
                        kept.append(text)
            except BaseException:
                process.terminate()
                raise
            finally:
                self.progress.clear()
        if process.returncode not in ok:
            tail = "\n".join(kept[-15:])
            raise StepError(f"{command[0]} failed with exit code {process.returncode}:\n{tail}")
        if kept:
            self.log.debug("%s", "\n".join(kept))

    def rsync_with_progress(self, command, ok=(0,)):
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
            command[:1] + ["--info=progress2", "--no-inc-recursive"] + command[1:], on_line, ok)

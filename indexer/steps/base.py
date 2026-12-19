import subprocess
import time

from ..errors import StepError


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

    def execute_with_progress(self, command, on_line):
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
        if process.returncode != 0:
            tail = "\n".join(kept[-15:])
            raise StepError(f"{command[0]} failed with exit code {process.returncode}:\n{tail}")
        if kept:
            self.log.debug("%s", "\n".join(kept))

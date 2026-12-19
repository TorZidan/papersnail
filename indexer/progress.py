"""A one-line progress bar on the terminal."""
import logging
import shutil
import sys

WIDTH = 30


class Progress:
    """Draws on stderr, and only if that is a terminal: cron mails and files stay free of it."""

    def __init__(self, enabled: bool):
        self.stream = sys.stderr
        self.enabled = enabled and self.stream.isatty()
        self.visible = False

    def update(self, label: str, fraction: float, details: str = ""):
        if not self.enabled:
            return
        fraction = min(max(fraction, 0), 1)
        full = int(WIDTH * fraction)
        line = f"  {label} [{'#' * full}{'-' * (WIDTH - full)}] {int(100 * fraction):3d}%  {details}"
        # A line longer than the terminal would wrap, and could not be overwritten.
        line = line[:shutil.get_terminal_size().columns - 1]
        self.stream.write(f"\r{line}\x1b[K")
        self.stream.flush()
        self.visible = True

    def clear(self):
        if self.visible:
            self.stream.write("\r\x1b[K")
            self.stream.flush()
            self.visible = False


class ConsoleHandler(logging.StreamHandler):
    """Removes the progress bar before it prints a message."""

    def __init__(self, progress: Progress):
        super().__init__(progress.stream)
        self.progress = progress

    def emit(self, record):
        self.progress.clear()
        super().emit(record)


def size(count: float) -> str:
    for unit in ("B", "KB", "MB"):
        if count < 1024:
            return f"{count:.0f} {unit}"
        count /= 1024
    return f"{count:.2f} GB"


def duration(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"

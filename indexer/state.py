"""File listings, change detection, and the files in .state/."""
import hashlib
import json
import os
from pathlib import Path

from .errors import StepError


def scan(folder: Path) -> dict:
    """Lists all files as {relative path: [size, mtime in ns]}. Follows links to folders."""
    result = {}
    if not folder.is_dir():
        return result

    def fail(error):
        raise error  # An unreadable folder must not look like an empty one.

    for parent, _, names in os.walk(folder, followlinks=True, onerror=fail):
        for name in names:
            full = os.path.join(parent, name)
            st = os.stat(full)
            result[os.path.relpath(full, folder)] = [st.st_size, st.st_mtime_ns]
    return result


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("ascii")).hexdigest()


def file_digest(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def write_atomic(path: Path, data: bytes):
    """Writes a file so that a crash leaves either the old or the new version."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with open(temp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def write_if_changed(path: Path, data: bytes) -> bool:
    """Leaves an identical file alone, so that its modification time stays the same."""
    try:
        if path.read_bytes() == data:
            return False
    except FileNotFoundError:
        pass
    write_atomic(path, data)
    return True


def ensure_link(link: Path, target: str):
    """Makes `link` a symbolic link to `target`. Never replaces a real file or folder."""
    if link.is_symlink():
        if os.readlink(link) == target:
            return
        link.unlink()
    elif link.exists():
        raise FileExistsError(f"{link} should be a link to {target}, but a real file or folder is there. "
                              f"Move it away and run again.")
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)


def link_ok(link: Path, target: str) -> bool:
    return link.is_symlink() and os.readlink(link) == target


def fill_template(template: Path, values: dict, markup: dict = None) -> bytes:
    """Replaces each @@NAME@@ in a page with the value as JavaScript source, and each @@NAME@@ of markup with
    that HTML as it is: its texts must already be escaped, with html.escape()."""
    page = template.read_text(encoding="utf-8")
    for key, value in values.items():
        if f"@@{key}@@" not in page:
            raise StepError(f"{template} has no @@{key}@@")
        # A "<" is escaped, as "</script>" in a text would end the script.
        page = page.replace(f"@@{key}@@", json.dumps(value).replace("<", "\\u003c"))
    for key, value in (markup or {}).items():
        if f"@@{key}@@" not in page:
            raise StepError(f"{template} has no @@{key}@@")
        page = page.replace(f"@@{key}@@", value)
    return page.encode("utf-8")


class StateStore:
    """One JSON file per step, holding what the step last did successfully."""

    def __init__(self, folder: Path):
        self.folder = folder

    def load(self, step: str) -> dict:
        try:
            data = json.loads((self.folder / f"{step}.json").read_text(encoding="ascii"))
        except (FileNotFoundError, ValueError):
            return {}  # Missing or damaged: the step simply runs again.
        return data if isinstance(data, dict) else {}

    def save(self, step: str, data: dict):
        write_atomic(self.folder / f"{step}.json", json.dumps(data, indent=1).encode("ascii"))

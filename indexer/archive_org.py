"""Finds files in a collection of the Internet Archive (archive.org).

Made for the "bitsavers" collection. Each of its items holds one PDF. The title of the item is the path of the
PDF, such as "dec :: pdp11 :: Some Manual", and its identifier ends with the size of the PDF in bytes.

Browsers can load the files from any website through https://archive.org/cors/<item>/<file>.
"""
import collections
import hashlib
import json
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

from .state import write_atomic

# The Archive removes some characters from file names, such as "+" and "#".
USUAL_NAME = re.compile(r"[A-Za-z0-9._-]+")


class Listing:
    """All items of a collection, kept on disk and shared by all indexes."""

    def __init__(self, collection: str, log):
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        self.path = cache / "papersnail" / f"archive.org-{collection}.json"
        self.collection = collection
        self.log = log

    def age_days(self) -> float:
        try:
            return (time.time() - self.path.stat().st_mtime) / 86400
        except FileNotFoundError:
            return float("inf")

    def version(self):
        return self.path.stat().st_mtime_ns if self.path.exists() else None

    def refresh(self):
        """Downloads the listing. Raises OSError or ValueError if that fails and there is no older one."""
        old = self._read()
        try:
            items = fetch_items(self.collection)
            if len(items) < 0.9 * len(old):
                raise ValueError(f"it has only {len(items)} items, down from {len(old)}")
            if not items:
                raise ValueError("it is empty")
        except (OSError, ValueError) as e:
            if not old:
                raise
            # An incomplete listing would cause many needless downloads and uploads.
            self.log.warning("Keeping the previous listing of archive.org, because the new one is not usable: %s", e)
            items = old
        write_atomic(self.path, json.dumps(items).encode("ascii"))

    def _read(self) -> list:
        try:
            return json.loads(self.path.read_text(encoding="ascii"))
        except (FileNotFoundError, ValueError):
            return []

    def match(self, files: dict, prefix: str) -> dict:
        """Returns {name: {"items": [...], "verify": bool}} for the files that the Archive seems to have.

        If "verify" is set, find() has to find the right item and file name by checksum.
        """
        by_title, by_size = collections.defaultdict(dict), collections.defaultdict(list)
        for identifier, title in self._read():
            size = re.search(r"_(\d+)$", identifier)
            if size:
                by_title[_normal(title)][int(size[1])] = identifier
                by_size[int(size[1])].append(identifier)
        result = {}
        for name, (size, _) in files.items():
            path = f"{prefix}/{name}" if prefix else name
            item = by_title.get(_normal(path.rsplit(".", 1)[0].replace("/", " :: ")), {}).get(size)
            if item:
                result[name] = {"items": [item], "verify": not USUAL_NAME.fullmatch(os.path.basename(name))}
            elif size > 10000 and 0 < len(by_size.get(size, [])) <= 5:
                result[name] = {"items": by_size[size], "verify": True}  # Perhaps moved or renamed.
        return result


class Found:
    """The file at archive.org that is identical to ours."""

    def __init__(self, item: str, name: str, files: list):
        self.item = item
        self.name = name
        self.location = f"{item}/{name}"
        # If a PDF has no text, the Archive runs OCR and adds a second PDF, which looks the same but has the text.
        stem = name.rsplit(".", 1)[0]
        self.searchable = next((f for f in files if f["name"] == f"{stem}_text.pdf"), None)


def find(items: list, md5: str):
    """Returns the Found file with this checksum, or None."""
    for item in items:
        files = _get_json("https://archive.org/metadata/" + urllib.parse.quote(item)).get("files", [])
        for file in files:
            if file.get("md5") == md5:
                return Found(item, file["name"], files)
    return None


def download(item: str, file: dict, target: Path):
    """Downloads a file of an item, and checks it."""
    url = f"https://archive.org/download/{urllib.parse.quote(item)}/{urllib.parse.quote(file['name'])}"

    def attempt():
        h = hashlib.md5()
        with urllib.request.urlopen(url, timeout=90) as response, open(target, "wb") as f:
            for block in iter(lambda: response.read(1 << 20), b""):
                h.update(block)
                f.write(block)
        if h.hexdigest() != file.get("md5"):
            raise OSError(f"{url} arrived damaged")

    _with_retries(attempt)


def fetch_items(collection: str) -> list:
    """Returns [[identifier, title], ...]."""
    items, cursor = [], None
    while True:
        query = {"q": f"collection:{collection}", "fields": "identifier,title", "count": 10000}
        if cursor:
            query["cursor"] = cursor
        page = _get_json("https://archive.org/services/search/v1/scrape?" + urllib.parse.urlencode(query))
        for item in page["items"]:
            title = item.get("title", "")
            items.append([item["identifier"], title if isinstance(title, str) else title[0]])
        cursor = page.get("cursor")
        if not cursor:
            return items


def _normal(title: str) -> str:
    return re.sub(r"[\s_]+", " ", title).strip().lower()


def _get_json(url: str) -> dict:
    def attempt():
        with urllib.request.urlopen(url, timeout=90) as response:
            return json.load(response)

    return _with_retries(attempt)


def _with_retries(attempt):
    """Some of the Archive's servers fail now and then. The next attempt often reaches another one."""
    for wait in (2, 10, None):
        try:
            return attempt()
        except (OSError, ValueError):
            if wait is None:
                raise
            time.sleep(wait)

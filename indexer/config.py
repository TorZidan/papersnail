"""Loads and validates the YAML files that describe the indexes.

Each index has its own file. Settings shared by all indexes are in defaults.yaml in the same folder.
"""
import re
import shutil
from pathlib import Path, PurePosixPath

import yaml

from .errors import ConfigError

DEFAULTS_FILE = "defaults.yaml"
STEP_NAMES = ["acquire", "locate", "ocr", "extract", "index", "publish"]

REQUIRED = object()

# step -> type -> key -> (accepted types, default)
SCHEMA = {
    "acquire": {
        "rsync": {
            "source": (str, REQUIRED),
            "include": (list, REQUIRED),
            "max_delete": (int, 50),
        },
        "command": {"command": (str, REQUIRED)},
        "rsync_list": {
            "source": (str, REQUIRED),
            "include": (list, REQUIRED),
            "exclude": (list, []),
            "max_delete": (int, 50),
        },
    },
    "locate": {
        "none": {},
        "archive_org": {
            "collection": (str, REQUIRED),
            "path_prefix": (str, ""),
            "host_larger_than_mb": ((int, float), 200),
            "refresh_days": ((int, float), 7),
            "use_ocr": (bool, True),
        },
    },
    "ocr": {"none": {}},
    "extract": {
        "pdf_to_html": {
            "workers": (int, 4),
            "timeout_seconds": ((int, float), 300),
            "max_failed_percent": ((int, float), 2),
        },
        "pdf_to_html_on_demand": {
            "workers": (int, 4),
            "timeout_seconds": ((int, float), 300),
            "max_failed_percent": ((int, float), 2),
            "batch_gb": ((int, float), 5),
            "min_free_gb": ((int, float), 10),
        },
    },
    "index": {
        "pagefind": {
            "binary": (str, REQUIRED),
            "language": (str, "en"),
            "short_name": (str, REQUIRED),
            "files_path": (str, REQUIRED),
            "site": (dict, REQUIRED),
        },
    },
    "publish": {
        "rclone": {
            "destination": (str, REQUIRED),
            "transfers": (int, 20),
            "max_delete": (int, 2000),
            "delete_old_files": (bool, True),
        },
    },
}

SITE_SCHEMA = {
    "title": (str, REQUIRED),
    "source_label": (str, REQUIRED),
    "source_url": (str, ""),
    "name": (str, ""),
    "description": (str, ""),
    "search_elsewhere": (dict, {}),
}

HOME_SCHEMA = {
    "title": (str, "Document search"),
    "source_label": (str, ""),
    "source_url": (str, ""),
    "how_page": (str, ""),
    "robots_txt": (str, ""),
    "site_url": (str, ""),
}


class Config:
    def __init__(self, name: str, root: Path, steps: dict, home: dict, folder: Path):
        self.folder = folder  # Where the configuration files are.
        self.name = name
        self.root = root
        self.steps = steps
        self.home = home  # Settings of the home page, shared by all indexes in the folder.
        self.input = root / "input"
        self.ocr = root / "ocr"
        self.text = root / "text"
        self.index = root / "index"
        self.output = root / "output"
        self.logs = root / "logs"
        self.state = root / ".state"

        # Where things are in output/ and at the destination, which several indexes can share.
        # Only this index may change or delete files in these two folders.
        short_name = steps["index"]["short_name"]
        self.on_demand = steps["acquire"]["type"] == "rsync_list"  # Most PDFs are not kept locally.
        self.files_path = str(PurePosixPath(steps["index"]["files_path"]))
        self.index_path = f"index/{short_name}"
        self.page = f"index-{short_name}.html"

    def as_dict(self) -> dict:
        """The complete settings, in the same form as in the YAML file."""
        return {"name": self.name, "root": str(self.root), "home": dict(self.home),
                "steps": {step: dict(settings) for step, settings in self.steps.items()}}


def load_config(path) -> Config:
    path = Path(path)
    data = _read(path)
    defaults_path = path.with_name(DEFAULTS_FILE)
    if defaults_path.exists():
        defaults = _read(defaults_path)
        if "name" in defaults:
            raise ConfigError(f"{defaults_path}: 'name' must be set for each index, not here")
        data = _merge(defaults, data)

    top = _check(data, {"name": (str, REQUIRED), "root": (str, REQUIRED), "steps": (dict, REQUIRED),
                        "home": (dict, {})}, "top level")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]*", top["name"]):
        raise ConfigError(f"name: only letters, digits, '.', '_' and '-' are allowed, and no '.' or '-' first: {top['name']!r}")
    root = Path(top["root"].replace("{name}", top["name"])).expanduser()
    if not root.is_absolute() or root == Path("/") or ".." in root.parts:
        raise ConfigError(f"root: must be the full path of a folder: {root}")

    unknown = set(top["steps"]) - set(STEP_NAMES)
    if unknown:
        raise ConfigError(f"steps: unknown step(s): {_names(unknown)}")
    steps = {}
    for step in STEP_NAMES:
        if step not in top["steps"] and step != "locate":
            raise ConfigError(f"steps: '{step}' is missing")
        steps[step] = _check_step(step, top["steps"].get(step, {"type": "none"}))
    _check_on_demand(steps)

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", steps["index"]["short_name"]):
        raise ConfigError(f"steps.index: 'short_name' can have only letters, digits, '_' and '-': "
                          f"{steps['index']['short_name']!r}")
    _check_files_path(steps["index"]["files_path"])
    steps["publish"]["destination"] = _check_destination(steps["publish"]["destination"])
    steps["index"]["binary"] = _find_program(steps["index"]["binary"])
    home = _check(top["home"], HOME_SCHEMA, "home")
    if home["site_url"]:
        if not re.fullmatch(r"https?://[^/\s]+(/\S*)?", home["site_url"]):
            raise ConfigError(f"home: 'site_url' must be an address such as https://example.org/: {home['site_url']!r}")
        home["site_url"] = home["site_url"].rstrip("/") + "/"
    for key in ("how_page", "robots_txt"):  # Files beside the settings
        if home[key]:
            file = path.parent.resolve() / home[key]
            if not file.is_file():
                raise ConfigError(f"home: '{key}' does not exist: {file}")
            home[key] = str(file)
    return Config(top["name"], root, steps, home, path.parent)


def index_files(folder) -> list:
    """The configuration files of all indexes in a folder."""
    folder = Path(folder)
    if not folder.is_dir():
        raise ConfigError(f"{folder} is not a folder")
    return sorted(p for p in folder.iterdir()
                  if p.suffix in (".yaml", ".yml") and p.name != DEFAULTS_FILE and not p.name.startswith("."))


def find_folders(places) -> list:
    """The folders with settings of indexes, among the direct subfolders of these places."""
    found = []
    for place in places:
        for folder in sorted(p for p in Path(place).iterdir() if p.is_dir() and not p.name.startswith(".")):
            if folder.resolve() not in [f.resolve() for f in found] and _has_settings(folder):
                found.append(folder)
    return found


def _has_settings(folder) -> bool:
    """Other YAML files, such as those of other programs, do not count."""
    try:
        return any("name" in data and "steps" in data for data in map(_read, index_files(folder)))
    except (ConfigError, OSError):
        return False


def check_conflicts(path, cfg: Config):
    """Refuses an index that shares its name, folder or published folders with another one beside it.

    One inside the other is refused too: publishing deletes whatever else is in those folders.
    """
    path = Path(path).resolve()
    for other_path in index_files(path.parent):
        if other_path.resolve() == path:
            continue
        try:
            other = load_config(other_path)
        except ConfigError:
            continue  # It cannot run, so it cannot do harm. Its own run reports the mistake.
        if cfg.name == other.name:
            raise ConfigError(f"{path.name} and {other_path.name} have the same name: {cfg.name}")
        pairs = [("root", cfg.root.resolve(), other.root.resolve())]
        pairs += [("published folder", mine, theirs) for mine in _published(cfg) for theirs in _published(other)]
        for what, mine, theirs in pairs:
            if mine == theirs or mine in theirs.parents or theirs in mine.parents:
                raise ConfigError(f"{path.name} and {other_path.name} have the same or overlapping {what}: "
                                  f"{mine} and {theirs}")


def _published(cfg) -> list:
    destination = PurePosixPath(cfg.steps["publish"]["destination"].replace(":", ":/", 1))
    return [destination / cfg.files_path, destination / cfg.index_path]


def _read(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        raise ConfigError(f"Cannot read {path}: {e}")
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected 'key: value' settings")
    return data


def _merge(defaults: dict, own: dict) -> dict:
    """Own settings win. A step of another type than in the defaults does not use their settings for it."""
    if "type" in own and "type" in defaults and own["type"] != defaults["type"]:
        return own
    result = dict(defaults)
    for key, value in own.items():
        both = isinstance(value, dict) and isinstance(defaults.get(key), dict)
        result[key] = _merge(defaults[key], value) if both else value
    return result


def _check_step(step, data) -> dict:
    types = SCHEMA[step]
    if not isinstance(data, dict) or data.get("type") not in types:
        raise ConfigError(f"steps.{step}: 'type' must be one of: {', '.join(types)}")
    settings = {k: v for k, v in data.items() if k != "type"}
    result = {"type": data["type"], **_check(settings, types[data["type"]], f"steps.{step}")}
    for key, value in result.items():
        if isinstance(value, (int, float)) and value < (1 if key in ("workers", "transfers") else 0):
            raise ConfigError(f"steps.{step}: '{key}' is too small: {value}")
    if step == "acquire" and "include" in result:
        if not result["include"] or not all(isinstance(p, str) for p in result["include"]):
            raise ConfigError("steps.acquire: 'include' must be a list of file name patterns")
        if not all(isinstance(p, str) for p in result.get("exclude", [])):
            raise ConfigError("steps.acquire: 'exclude' must be a list of patterns")
    if step == "index":
        site = _check(result["site"], SITE_SCHEMA, "steps.index.site")
        if site["search_elsewhere"]:
            where = "steps.index.site.search_elsewhere"
            site["search_elsewhere"] = _check(site["search_elsewhere"], {"text": (str, REQUIRED), "url": (str, REQUIRED)}, where)
            if "{query}" not in site["search_elsewhere"]["url"]:
                raise ConfigError(f"{where}: 'url' must contain {{query}}")
        result["site"] = site
    return result


def _check_on_demand(steps):
    listed, on_demand = steps["acquire"]["type"] == "rsync_list", steps["extract"]["type"] == "pdf_to_html_on_demand"
    if listed != on_demand:
        raise ConfigError("steps: 'rsync_list' in acquire and 'pdf_to_html_on_demand' in extract need each other")
    if steps["locate"]["type"] != "none" and not listed:
        raise ConfigError("steps.locate: needs 'rsync_list' in acquire and 'pdf_to_html_on_demand' in extract")


def _check(data, schema, where) -> dict:
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: expected a set of 'key: value' settings")
    unknown = set(data) - set(schema)
    if unknown:
        raise ConfigError(f"{where}: unknown setting(s): {_names(unknown)}")
    result = {}
    for key, (kind, default) in schema.items():
        if key not in data:
            if default is REQUIRED:
                raise ConfigError(f"{where}: '{key}' is missing")
            result[key] = default
            continue
        value = data[key]
        if not isinstance(value, kind) or (isinstance(value, bool) and kind is not bool):
            raise ConfigError(f"{where}: '{key}' has the wrong type: {value!r}")
        result[key] = value
    return result


def _find_program(value) -> str:
    """A bare name is looked up in PATH. "~" is the home folder."""
    if "/" in value:
        return str(Path(value).expanduser())
    return shutil.which(value) or value


def _names(keys) -> str:
    return ", ".join(sorted(str(k) for k in keys))


def _check_files_path(value):
    parts = PurePosixPath(value).parts
    if not parts or value.startswith("/") or ".." in parts or len(parts) < 2 or parts[0] == "index":
        raise ConfigError(
            f"steps.index: 'files_path' must be a relative path of at least two folders, "
            f"not starting with 'index': {value!r}")


def _check_destination(value) -> str:
    remote = re.fullmatch(r"([\w .+@-]+):(.*)", value)
    path = remote.group(2) if remote else value
    parts = [p for p in path.split("/") if p]
    if ".." in parts or "." in parts:
        raise ConfigError(f"steps.publish: 'destination' must not contain '.' or '..': {value!r}")
    if not remote and not value.startswith("/"):
        raise ConfigError(f"steps.publish: 'destination' must be 'remote:bucket', 'remote:bucket/folder' or a full path: {value!r}")
    if not parts:
        raise ConfigError(f"steps.publish: 'destination' must name at least a bucket or folder: {value!r}")
    lead = "/" if path.startswith("/") else ""
    return (remote.group(1) + ":" if remote else "") + lead + "/".join(parts)

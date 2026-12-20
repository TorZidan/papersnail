"""The shared pages: index.html, which lists all published indexes, pdf-viewer.html, how.html and the icons.

They belong to the destination and not to one index. They are made from all configuration files in the
folder, and refreshed whenever an index is published.
"""
from pathlib import Path

from .config import index_files, load_config
from .errors import ConfigError, StepError
from .state import StateStore, fill_template

SITE = Path(__file__).resolve().parents[1] / "site"
ICONS = ("favicon.ico", "favicon.svg", "apple-touch-icon.png")


def destinations(folder) -> list:
    return sorted({cfg.steps["publish"]["destination"] for cfg in configs(folder)})


def write_pages(folder, destination: str, target: Path, publishing: str = None):
    """Writes the pages for one destination. `publishing` is the index that is being published right now.

    Without a destination, they list all indexes that have been built, published or not.
    """
    indices, home = [], None
    for cfg in configs(folder):
        store = StateStore(cfg.state)
        state = store.load("index")
        published = cfg.name == publishing or store.load("publish").get("destination") == destination
        if "files" not in state:
            continue
        if destination and (cfg.steps["publish"]["destination"] != destination or not published):
            continue
        home = home or cfg.home
        site = cfg.steps["index"]["site"]
        indices.append({"page": cfg.page, "label": site["name"] or site["source_label"],
                        "description": site["description"],
                        "files_path": cfg.files_path, "index_path": cfg.index_path, "source_url": site["source_url"],
                        "file_count": state["files"], "searchable_count": state["pages"],
                        "last_change_date": state["date"]})
    if not indices:
        raise StepError(f"No index has been published to {destination} yet" if destination
                        else f"No index in {folder} has been built yet")
    indices.sort(key=lambda index: index["label"].lower())
    target.mkdir(parents=True, exist_ok=True)
    (target / "index.html").write_bytes(fill_template(SITE / "home.html", {
        "PAGE_TITLE": home["title"], "SOURCE_LABEL": home["source_label"], "SOURCE_URL": home["source_url"],
        "HOW_PAGE": "how.html" if home["how_page"] else "", "INDICES": indices}))
    (target / "pdf-viewer.html").write_bytes(viewer_page(indices))
    for icon in ICONS:
        (target / icon).write_bytes((SITE / icon).read_bytes())
    if home["how_page"]:
        (target / "how.html").write_bytes(Path(home["how_page"]).read_bytes())
    if home["robots_txt"]:
        (target / "robots.txt").write_bytes(Path(home["robots_txt"]).read_bytes())


def viewer_page(indices) -> bytes:
    """The PDF viewer, which links each document to the place it came from."""
    sources = [{key: index[key] for key in ("files_path", "index_path", "source_url")} for index in indices]
    return fill_template(SITE / "pdf-viewer.html", {"SOURCES": sources})


def configs(folder):
    """The settings of all indexes in the folder."""
    for path in index_files(folder):
        try:
            yield load_config(path)
        except ConfigError:
            pass  # Its own run reports the mistake.

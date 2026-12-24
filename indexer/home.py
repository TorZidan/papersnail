"""The shared pages: index.html, which lists all published indexes, pdf-viewer.html, how.html and the icons.

They belong to the destination and not to one index. They are made from all configuration files in the
folder, and refreshed whenever an index is published.
"""
import html
import time
import urllib.parse
from pathlib import Path

from .config import index_files, load_config
from .errors import ConfigError, StepError
from .state import StateStore, fill_template

SITE = Path(__file__).resolve().parents[1] / "site"
ICONS = ("favicon.ico", "favicon.svg", "apple-touch-icon.png")


def heading(title, source_label, source_url) -> str:
    """The heading of a page, as HTML: "Search of <link to the source> PDF documents", or else the title."""
    if source_label and source_url:
        link = f'<a href="{html.escape(source_url)}" target="_blank" rel="noopener noreferrer">{html.escape(source_label)}</a>'
        return f"Search of {link} PDF documents"
    return html.escape(title)


def head_markup(title, description, source_label, source_url, site_url="", page="") -> dict:
    """The title, the description and the heading of a page, as HTML, so that search engines see them without
    running the page's JavaScript.

    With the site's address, also the page's canonical address, so that search engines take "/" and "/index.html",
    or a search page with and without "?q=...", for one page.
    """
    canonical = f'<link rel="canonical" href="{html.escape(site_url + urllib.parse.quote(page))}">' if site_url else ""
    return {"TITLE_HTML": html.escape(title), "DESCRIPTION_HTML": html.escape(description),
            "HEADING_HTML": heading(title, source_label, source_url), "CANONICAL_HTML": canonical}


DESCRIPTION_LENGTH = 155  # Search engines show about this many characters of a page's description.


def home_description(home, indices) -> str:
    """Such as "Full-text search of 24,413 PDF documents from Bitsavers.org: DEC, Magazines, Apple and 17 more.": the
    largest indexes first, as many as fit in DESCRIPTION_LENGTH."""
    total = sum(index["file_count"] for index in indices)
    source = f" from {home['source_label']}" if home["source_label"] else ""
    start = f"Full-text search of {total:,} PDF documents{source}: "
    labels = [index["label"] for index in sorted(indices, key=lambda index: -index["file_count"])]
    for count in range(len(labels), 0, -1):
        rest = len(labels) - count
        text = start + ", ".join(labels[:count]) + (f" and {rest} more" if rest else "") + "."
        if len(text) <= DESCRIPTION_LENGTH or count == 1:
            return text


def index_table(indices) -> dict:
    """The head and the rows of the home page's table of indexes, as HTML. They are in the page itself, and not
    made by JavaScript, so that search engines see the links to the search pages."""
    has_descriptions = any(index["description"] for index in indices)
    about = "<th>About</th>" if has_descriptions else ""
    head = f'<tr><th>Documents</th>{about}<th class="number">Files</th><th class="date">Last updated</th></tr>'
    rows = []
    for index in indices:
        searchable = f"{index['searchable_count']:,} of them are searchable; the others have no text"
        description = f"<td>{html.escape(index['description'])}</td>" if has_descriptions else ""
        rows.append(f'<tr><td><a href="{html.escape(index["page"])}">{html.escape(index["label"])}</a></td>{description}'
                    f'<td class="number" title="{searchable}">{index["file_count"]:,}</td>'
                    f'<td class="date">{html.escape(index["last_change_date"])}</td></tr>')
    return {"TABLE_HEAD_HTML": head, "TABLE_ROWS_HTML": "\n                ".join(rows)}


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
    markup = head_markup(home["title"], home_description(home, indices), home["source_label"], home["source_url"],
                         home["site_url"])
    (target / "index.html").write_bytes(fill_template(SITE / "home.html", {}, {
        **markup, **index_table(indices),
        "HOW_HTML": '<p><a href="how.html">How it works</a></p>' if home["how_page"] else ""}))
    (target / "pdf-viewer.html").write_bytes(viewer_page(indices))
    for icon in ICONS:
        (target / icon).write_bytes((SITE / icon).read_bytes())
    if home["how_page"]:
        (target / "how.html").write_bytes(Path(home["how_page"]).read_bytes())
    if home["robots_txt"]:
        (target / "robots.txt").write_bytes(Path(home["robots_txt"]).read_bytes())
    if home["site_url"]:
        (target / "sitemap.xml").write_bytes(sitemap(home, indices))


def sitemap(home, indices) -> bytes:
    """The list of pages for search engines: the home page, the search pages and how.html.

    The PDF viewer is left out, as it shows nothing without a document.
    """
    pages = [("", max(index["last_change_date"] for index in indices))]
    pages += [(index["page"], index["last_change_date"]) for index in indices]
    if home["how_page"]:
        pages.append(("how.html", time.strftime("%Y-%m-%d", time.localtime(Path(home["how_page"]).stat().st_mtime))))
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for page, date in pages:
        url = html.escape(home["site_url"] + urllib.parse.quote(page))
        lines.append(f"  <url><loc>{url}</loc><lastmod>{date}</lastmod></url>")
    lines.append("</urlset>")
    return ("\n".join(lines) + "\n").encode("utf-8")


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

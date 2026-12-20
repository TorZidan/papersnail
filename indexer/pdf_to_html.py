"""Converts one PDF file to an HTML file with its text, one <div> per page, for Pagefind.

Runs as a separate process for each file, because a damaged
PDF can crash or hang MuPDF:  python -m indexer.pdf_to_html SOURCE.pdf TARGET.html TITLE
Prints {"pages": ..., "chars": ...}. Exit codes: 1 = bad PDF, 3 = cannot write the result.
"""
import html
import json
import re
import sys
from pathlib import Path

import fitz  # PyMuPDF

from .state import write_if_changed

# Increase this after any change that affects the HTML, to convert all files again.
EXTRACTOR_VERSION = 1

HEAD = """<!DOCTYPE html>
<html lang="en">
<head>
  <title>{title}</title>
  <meta charset='utf-8'>
  <style>
    body {{ background-color: #f0f2f5; font-family: -apple-system, BlinkMacSystemFont, sans-serif; display: flex; flex-direction: column; align-items: center; padding: 40px 0; margin: 0; }}
    .page {{ background-color: white; width: 850px; margin-bottom: 30px; padding: 60px; box-shadow: 0 4px 12px rgba(0,0,0,0.15); box-sizing: border-box; display: flex; flex-direction: column; min-height: 1100px; }}
    .content {{ flex-grow: 1; white-space: pre-wrap; word-wrap: break-word; font-family: 'SFMono-Regular', Consolas, 'Liberation Mono', Menlo, monospace; font-size: 13px; line-height: 1.45; color: #24292e; }}
    .footer {{ text-align: center; font-size: 12px; color: #6a737d; border-top: 1px solid #e1e4e8; padding-top: 20px; margin-top: 20px; }}
  </style>
</head>
<body>"""


def convert(source: Path, title: str):
    """Returns (html text, number of pages, number of non-blank characters at page level)."""
    title = title.encode("utf-8", "replace").decode("utf-8")
    parts = [HEAD.format(title=html.escape(title))]
    chars = 0
    with fitz.open(source, filetype="pdf") as doc:
        if doc.needs_pass:
            raise ValueError("the PDF is protected by a password")
        for page in doc:
            text = page.get_text()
            chars += len(text.strip())
            parts.append('<div class="page">')
            parts.append(f'<div class="content">\n{html.escape(text)}\n</div>')
            parts.append(f'<div data-pagefind-ignore class="footer">Page {page.number + 1}</div>')
            parts.append("</div>")
        pages = doc.page_count
    parts += ["</body>", "</html>"]
    return "\n".join(parts), pages, chars


def set_location(path: Path, archive):
    """Records in the HTML where the PDF is at archive.org. Pagefind adds it to the search results."""
    text = path.read_text(encoding="utf-8")
    new = re.sub(r'<meta data-pagefind-meta="archive\[content\]" content="[^"]*">\n', "", text, count=1)
    if archive:
        tag = f'<meta data-pagefind-meta="archive[content]" content="{html.escape(archive)}">\n'
        new = new.replace("</head>\n", tag + "</head>\n", 1)
    if new != text:
        write_if_changed(path, new.encode("utf-8"))


def main():
    source, target = Path(sys.argv[1]), Path(sys.argv[2])
    try:
        text, pages, chars = convert(source, sys.argv[3])
    except Exception as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    try:
        write_if_changed(target, text.encode("utf-8", "replace"))
    except OSError as e:
        print(f"Cannot write {target}: {e}", file=sys.stderr)
        return 3
    print(json.dumps({"pages": pages, "chars": chars}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

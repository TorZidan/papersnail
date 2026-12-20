"""The command "serve-local": all indexes of a folder as one website on this computer, as if they were published.

Nothing is copied. The files come from the output/ folder of each index, and the shared pages are made when a
browser asks for them, so that changes are visible after reloading the page.
"""
import http.server
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

from . import home
from .errors import StepError

CONFIG_SECONDS = 3  # How long the settings are remembered. One search can take more than 100 requests.
SHARED_PAGES = ("index.html", "pdf-viewer.html", "how.html", "robots.txt", "sitemap.xml") + home.ICONS


def make_server(folder, bind: str, port: int) -> http.server.ThreadingHTTPServer:
    """Raises StepError if there is nothing to show yet, and OSError if the port is in use."""
    class FolderHandler(Handler):
        configs = Path(folder)

    _shared_page(folder, "index.html")
    return Server((bind, port), FolderHandler)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ConnectionError):  # Browsers often cancel downloads.
            super().handle_error(request, client_address)


class Handler(http.server.SimpleHTTPRequestHandler):
    configs = None
    known = (float("-inf"), [])  # when the settings were read, and the settings

    def do_GET(self):
        self._answer(super().do_GET)

    def do_HEAD(self):
        self._answer(super().do_HEAD)

    def _answer(self, send_file):
        name = self._name()
        if name in SHARED_PAGES:
            self._send_shared_page(name)
        elif name and Path(self.translate_path(self.path)).is_file():
            send_file()
        else:
            self.send_error(404)

    def _name(self) -> str:
        """The path of the request, such as "pdf/dec/x.pdf", or "" if it is not valid."""
        name = urllib.parse.unquote(self.path.split("?")[0].split("#")[0], errors="surrogateescape")[1:] or "index.html"
        return "" if "\0" in name or any(part in ("", ".", "..") for part in name.split("/")) else name

    def translate_path(self, path):
        """Finds the index that has this file, or returns "" if none of them publishes it."""
        name = self._name()
        if time.monotonic() - self.known[0] > CONFIG_SECONDS:
            type(self).known = (time.monotonic(), list(home.configs(self.configs)))
        for cfg in self.known[1]:
            if name == cfg.page or name.startswith((cfg.files_path + "/", cfg.index_path + "/")):
                return str(cfg.output / name)
        return ""

    def _send_shared_page(self, name):
        try:
            content = _shared_page(self.configs, name)
        except FileNotFoundError:  # Such as how.html or robots.txt, if they are not set.
            self.send_error(404)
            return
        except (StepError, OSError) as e:
            self.send_error(404, explain=str(e))
            return
        self.send_response(200)
        self.send_header("Content-Type", self.guess_type(name))
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")  # Browsers ask each time if the file has changed.
        super().end_headers()

    def log_request(self, code="-", size="-"):
        pass  # Only errors are printed.


def _shared_page(folder, name) -> bytes:
    with tempfile.TemporaryDirectory() as temp:
        home.write_pages(folder, None, Path(temp))
        return (Path(temp) / name).read_bytes()

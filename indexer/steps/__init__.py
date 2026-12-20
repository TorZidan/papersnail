from .acquire import Acquire
from .extract import Extract
from .extract_on_demand import ExtractOnDemand
from .index import Index
from .list_source import ListSource
from .locate import LocateArchiveOrg, LocateNone
from .ocr import Ocr
from .publish import Publish

# (step, type in the configuration) -> class
STEPS = {
    ("acquire", "rsync"): Acquire,
    ("acquire", "command"): Acquire,
    ("acquire", "rsync_list"): ListSource,
    ("locate", "none"): LocateNone,
    ("locate", "archive_org"): LocateArchiveOrg,
    ("ocr", "none"): Ocr,
    ("extract", "pdf_to_html"): Extract,
    ("extract", "pdf_to_html_on_demand"): ExtractOnDemand,
    ("index", "pagefind"): Index,
    ("publish", "rclone"): Publish,
}


def make_step(name, ctx):
    return STEPS[name, ctx.cfg.steps[name]["type"]](ctx)

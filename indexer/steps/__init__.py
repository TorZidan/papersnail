from .acquire import Acquire
from .extract import Extract
from .index import Index
from .ocr import Ocr
from .publish import Publish

STEPS = {"acquire": Acquire, "ocr": Ocr, "extract": Extract, "index": Index, "publish": Publish}

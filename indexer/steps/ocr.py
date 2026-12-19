from ..errors import StepError
from ..state import ensure_link, link_ok
from .base import Step


class Ocr(Step):
    """Type 'none': no OCR. ocr/ is a link to input/, and the later steps read only ocr/."""
    name = "ocr"

    def pending(self):
        return None if link_ok(self.cfg.ocr, "input") else "create the link ocr -> input"

    def run(self):
        try:
            ensure_link(self.cfg.ocr, "input")
        except FileExistsError as e:
            raise StepError(str(e))
        self.save_state()

from .. import archive_org
from ..errors import StepError
from ..state import digest
from .base import Step


class LocateNone(Step):
    """Type 'none': we host all files."""
    name = "locate"

    def pending(self):
        return None

    def run(self):
        pass


class LocateArchiveOrg(Step):
    """Type 'archive_org': finds the files that visitors can load from archive.org, so that we need not host them."""
    name = "locate"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.listing = archive_org.Listing(self.settings["collection"], self.log)

    def _signature(self):
        return digest([self.settings, self.source_files(), self.listing.version()])

    def pending(self):
        if self.forced:
            return "forced"
        if self.listing.age_days() > self.settings["refresh_days"]:
            return "the listing of archive.org is missing or old"
        return None if self.load_state().get("signature") == self._signature() else "the files or settings have changed"

    def run(self):
        if self.forced or self.listing.age_days() > self.settings["refresh_days"]:
            self.log.info("Downloading the listing of archive.org")
            try:
                self.listing.refresh()
            except (OSError, ValueError, KeyError) as e:
                raise StepError(f"Cannot get the listing of archive.org: {e}")
        files = self.source_files()
        limit = self.settings["host_larger_than_mb"] * 1e6
        found = self.listing.match(files, self.settings["path_prefix"])
        # archive.org sends only whole files to other websites, so we host large ones, to load them in parts.
        large = [name for name in found if files[name][0] > limit]
        for name in large:
            found[name]["large"] = True
        self.save_state(signature=self._signature(), files=found)
        self.log.info("At archive.org: %d of %d files. To host: %d, of which %d only because of their size",
                      len(found), len(files), len(files) - len(found) + len(large), len(large))

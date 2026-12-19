class ConfigError(Exception):
    """The configuration file is wrong. Nothing has been run."""


class StepError(Exception):
    """A step failed. The steps after it must not run."""

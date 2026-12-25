"""The modules of the archive-page adapter's wrapper (`../wrapper.py`).

The image installs this package beside the wrapper, and `pyproject.toml` puts it on pytest's and
ty's import path, so it is `archive_page` everywhere (ADR-0040).
"""

from adapters.shared.contract import note as _note

NAME = "archive-page"


def note(message: str) -> None:
    """A line on stderr under the adapter's name, which vante keeps as an artifact."""
    _note(NAME, message)

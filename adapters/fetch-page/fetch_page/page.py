"""Which answers are pages the wrapper keeps, and what it records about one."""

import codecs
from collections.abc import Mapping
from dataclasses import dataclass

from adapters.shared.responses import (
    LIMIT_STATUSES,
    MAX_BODY_BYTES,
    REDIRECT_STATUSES,
    media_type_of,
)

PAGE_TYPES = {"text/html": "html", "application/xhtml+xml": "xhtml", "text/plain": "txt"}
"""The media types a page may have, with the suffix its artifact gets."""
HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
"""The page types trafilatura reads."""


@dataclass(frozen=True)
class Page:
    final_url: str
    status: int
    media_type: str
    title: str | None


def wants_body(status: int, headers: Mapping[str, str]) -> bool:
    """Whether the wrapper reads an answer's body: only a page it may keep."""
    return (
        status not in REDIRECT_STATUSES
        and status not in LIMIT_STATUSES
        and media_type_of(headers.get("content-type", "")) in PAGE_TYPES
        and not is_too_long(headers)
    )


def is_too_long(headers: Mapping[str, str]) -> bool:
    length = headers.get("content-length", "").strip()
    return length.isascii() and length.isdigit() and int(length) > MAX_BODY_BYTES


def charset_of(content_type: str) -> str:
    for parameter in content_type.split(";")[1:]:
        key, _, value = parameter.partition("=")
        if key.strip().lower() == "charset":
            name = value.strip().strip('"').lower()
            try:
                return codecs.lookup(name).name
            except LookupError:
                return "utf-8"
    return "utf-8"

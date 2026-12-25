"""Captures as the Wayback Machine names them, and the CDX API that lists them."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlencode, urlsplit

from adapters.shared.contract import SubjectFailed

WAYBACK = "https://web.archive.org/web/"
CDX_API = "https://web.archive.org/cdx/search/cdx"
HTML_TYPES = ("text/html", "application/xhtml+xml")
"""The media types a capture may have: what trafilatura reads as a page."""
_TIMESTAMP = re.compile(r"[0-9]{14}")
_CAPTURE_PATH = re.compile(r"/web/(?P<timestamp>[0-9]{14})id_/(?P<original>.+)", re.DOTALL)


@dataclass(frozen=True)
class Capture:
    """One capture as the CDX API lists it."""

    timestamp: str
    """14 digits, `YYYYMMDDhhmmss` in UTC."""
    original: str
    """The URL the Internet Archive captured."""

    def __post_init__(self) -> None:
        try:
            datetime.strptime(self.timestamp, "%Y%m%d%H%M%S")
        except ValueError:
            raise SubjectFailed("invalid capture timestamp") from None

    @property
    def raw_url(self) -> str:
        """The capture as it was recorded, without the Wayback Machine's rewriting."""
        return f"{WAYBACK}{self.timestamp}id_/{self.original}"

    @property
    def wayback_url(self) -> str:
        """The capture as a person views it in the Wayback Machine."""
        return f"{WAYBACK}{self.timestamp}/{self.original}"

    @property
    def captured_at(self) -> str:
        """The capture's time in ISO 8601."""
        moment = datetime.strptime(self.timestamp, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        return moment.isoformat().replace("+00:00", "Z")


def cdx_url(url: str) -> str:
    """The CDX API query for the newest capture of `url` with status 200 and an HTML type."""
    types = "|".join(re.escape(media_type) for media_type in HTML_TYPES)
    query = urlencode(
        [
            ("url", url),
            ("output", "json"),
            ("fl", "timestamp,original,mimetype,statuscode,digest,length"),
            ("filter", "statuscode:200"),
            ("filter", f"mimetype:({types})"),
            # A negative limit returns the last, that is newest, matches.
            ("limit", "-1"),
        ]
    )
    return f"{CDX_API}?{query}"


def newest_capture(body: bytes) -> Capture | None:
    """The newest capture in a CDX API JSON answer, or `None` if it lists none.

    Raises `SubjectFailed` for an answer that isn't the CDX API's JSON.
    """
    try:
        rows = json.loads(body) if body.strip() else []
    except ValueError:
        raise SubjectFailed("the CDX API's answer isn't JSON") from None
    if not isinstance(rows, list) or not all(isinstance(row, list) for row in rows):
        raise SubjectFailed("the CDX API's answer isn't a list of rows")
    if not rows:
        return None
    fields, *matches = rows
    if not all(isinstance(key, str) for key in fields) or not {
        "timestamp",
        "original",
        "statuscode",
        "mimetype",
    }.issubset(fields):
        raise SubjectFailed("missing or invalid CDX fields")
    captures = []
    for row in matches:
        values = dict(zip(fields, row, strict=False))
        timestamp, original = values.get("timestamp"), values.get("original")
        # The query filters already; this guards against a server that ignores them.
        if (
            isinstance(timestamp, str)
            and _TIMESTAMP.fullmatch(timestamp)
            and isinstance(original, str)
            and is_web_url(original)
            and values.get("statuscode") == "200"
            and values.get("mimetype") in HTML_TYPES
        ):
            captures.append(Capture(timestamp, original))
    return max(captures, key=lambda capture: capture.timestamp, default=None)


def capture_at(url: str) -> Capture:
    """The capture a Wayback Machine redirect points to, which must stay a raw capture."""
    parts = urlsplit(url)
    match = _CAPTURE_PATH.fullmatch(parts.path + (f"?{parts.query}" if parts.query else ""))
    if f"{parts.scheme}://{parts.netloc}/web/" != WAYBACK or match is None:
        raise SubjectFailed("the capture redirected away from the Wayback Machine's raw captures")
    return Capture(match["timestamp"], match["original"])


def is_web_url(url: str) -> bool:
    if any(char.isspace() or not char.isprintable() for char in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(parts.hostname)

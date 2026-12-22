"""Hide the parts of a URL that may carry credentials, whether vante knows them or not."""

from urllib.parse import urlsplit, urlunsplit


def redact_url(url: str) -> str:
    """Return `url` with any userinfo and query string replaced by `***`.

    Use it wherever an endpoint URL is written down (artifacts, evidence, error
    messages): a URL from the global config or a `VANTE_*` variable may carry
    credentials, as userinfo or as a query parameter such as `?key=…`, and
    those must never end up in a project (ADR-0014). Scheme, host and path stay,
    because they are what provenance needs.
    """
    parts = urlsplit(url)
    netloc = parts.netloc
    if "@" in netloc:
        netloc = f"***@{netloc.rpartition('@')[2]}"
    redacted = urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    # Built by hand because urlunsplit drops an empty query's `?`, which would
    # record a different endpoint.
    if "?" in url.partition("#")[0]:
        redacted += "?***" if parts.query else "?"
    if parts.fragment:
        redacted += f"#{parts.fragment}"
    return redacted

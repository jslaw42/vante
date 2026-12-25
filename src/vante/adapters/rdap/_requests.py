"""One request to an RDAP server and the redirects it may follow."""

from urllib.parse import urljoin, urlsplit

from vante.adapters.http import SourceClient, SourceError
from vante.schema import (
    SubjectOutcomeRecord,
    VanteId,
)

REQUEST_TIMEOUT = 20.0
"""Seconds one request to IANA or an RDAP server may take."""

MAX_REDIRECTS = 3
"""How many redirects between RDAP servers one lookup follows, such as from one RIR to another
for a block transferred between them."""

RDAP_MEDIA_TYPE = "application/rdap+json"

_REDIRECTS = frozenset({301, 302, 303, 307, 308})


async def request_answer(
    client: SourceClient, subject: VanteId, url: str, hosts: frozenset[str]
) -> tuple[str, bytes] | SubjectOutcomeRecord | None:
    """The URL that answered and its body, `None` if the server has no such record, or
    `subject`'s outcome when the lookup failed.

    Redirects are followed, up to `MAX_REDIRECTS`, only to `https` URLs on `hosts`.
    """
    failed = SubjectOutcomeRecord(subject=subject, status="failed")
    for _ in range(MAX_REDIRECTS + 1):
        try:
            response = await client.send(
                "GET",
                url,
                headers={"Accept": RDAP_MEDIA_TYPE},
                timeout=REQUEST_TIMEOUT,
                follow_redirects=False,
            )
        except SourceError as error:
            return error.outcome(subject)
        if response.status_code in _REDIRECTS:
            target = urljoin(url, response.headers.get("location", ""))
            parts = urlsplit(target)
            if (
                parts.scheme != "https"
                or parts.hostname not in hosts
                or parts.port not in (None, 443)
                or parts.username is not None
            ):
                return failed
            url = target
            continue
        if response.status_code == 404:
            return None
        if not response.is_success:
            return failed
        return url, response.content
    return failed

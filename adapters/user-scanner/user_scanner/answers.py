"""user-scanner's JSON results, and each module's answer in them."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

from adapters.shared.contract import SubjectFailed
from user_scanner.allowlist import Module, site_name

_STATUSES = frozenset({"Registered", "Not Registered", "Error", "Skipped"})
_RATE_LIMITED = re.compile(r"\b429\b|rate[ -]?limit", re.IGNORECASE)
_SERVER_ERROR = re.compile(r"\b5[0-9]{2}\b")

type RawResult = dict[str, object]


@dataclass(frozen=True)
class Answer:
    """One module's final answer for one email."""

    module: str
    status: str
    reason: str
    extra: Mapping[str, object]

    @property
    def definitive(self) -> bool:
        return self.status in ("Registered", "Not Registered")

    @property
    def rate_limited(self) -> bool:
        return self.status == "Error" and _RATE_LIMITED.search(self.reason) is not None

    @property
    def retryable(self) -> bool:
        return self.rate_limited or (
            self.status == "Error" and _SERVER_ERROR.search(self.reason) is not None
        )


def read_results(raw: bytes) -> list[RawResult]:
    try:
        results = json.loads(raw)
    except ValueError as error:
        raise SubjectFailed(f"output isn't JSON: {error}") from None
    if not isinstance(results, list):
        raise SubjectFailed("output isn't a list of results")
    checked: list[RawResult] = []
    for result in results:
        if not isinstance(result, dict):
            raise SubjectFailed("output isn't a list of results")
        checked.append(result)
    return checked


def read_answer(result: RawResult, allowlist: Mapping[str, Module]) -> tuple[str, Answer]:
    """The address and the answer in one of user-scanner's JSON results."""
    status, site, email = result.get("status"), result.get("site_name"), result.get("email")
    reason, extra = result.get("reason", ""), result.get("extra", {})
    if (
        status not in _STATUSES
        or not isinstance(site, str)
        or not isinstance(email, str)
        or not isinstance(reason, str)
        or not isinstance(extra, dict)
    ):
        raise SubjectFailed(f"not a result: {json.dumps(result)[:200]}")
    modules = {site_name(module): module for module in allowlist}
    if site not in modules:
        raise SubjectFailed(f"a result from {site!r}, which isn't on the module allowlist")
    return email, Answer(modules[site], str(status), reason, extra)

"""A fake maigret, the reports it writes, and what the maigret wrapper makes of them."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from wrapper_support import printed

from adapters.maigret import wrapper
from vante.schema import (
    CONTRACT_VERSION,
    ClaimedRelationRecord,
    ClaimRecord,
    ContractRecord,
    EntityRecord,
    EntityType,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    parse_record,
)

FIXTURES = Path(__file__).parent / "fixtures" / "maigret"
RECORDED = FIXTURES / "blue.jsonl"
VERSION = "0.6.7"
# The recorded profiles worth recording, by platform: high confidence, with the account
# maigret extracted, and medium confidence. The rest are low confidence (DEV Community,
# tilda.ws, Vgtimes/Games, Flickr, Vimeo) or similar-name searches (StackOverflow, MirTesen).
HIGH = {
    "github": "https://github.com/blue",
    "twitter": "https://twitter.com/blue",
    "twitch": "https://twitchtracker.com/blue",
    "youtube": "https://www.youtube.com/@blue/about",
    "wikimapiasearch": "http://wikimapia.org/user/tools/users_rating/?username=blue",
    "mastodon.social": "https://mastodon.social/@blue",
    "calendly": "https://calendly.com/blue",
    "lemmy-world": "https://lemmy.world/u/blue",
    "tumblr": "https://www.tumblr.com/blue",
}
ACCOUNTS = [
    "github:100001",
    "twitter:100002",
    "twitch:100003",
    "youtube:UC0000000000000000100004",
    "wikimapia:100005",
    "mastodon.social:100006",
    "calendly:100007",
    "lemmy-world:100009",
]
MEDIUM = {
    "lesswrong": "https://www.lesswrong.com/users/@blue",
    "odysee": "https://odysee.com/@blue",
}


def adapter_input(*inputs: tuple[str, str], settings: dict[str, object] | None = None) -> str:
    return json.dumps(
        {
            "contract_version": CONTRACT_VERSION,
            "inputs": [{"id": id_, "type": "username", "value": value} for id_, value in inputs],
            "settings": {} if settings is None else settings,
        }
    )


@dataclass(frozen=True)
class SiteCheck:
    """How maigret checked a site for a username, and the status the site answered with."""

    kind: str = "message"
    presence: bool = True
    """The site has a text that only a profile shows."""
    absence: bool = True
    """The site has a text that only a missing profile shows."""
    similar: bool = False
    """The site searches for similar names."""
    http_status: object = 200


FOUND_BY_BOTH_TEXTS = SiteCheck()


def report_line(
    username: str,
    site: str,
    *,
    ids: dict[str, object] | None = None,
    confidence: str | None = None,
    check: SiteCheck = FOUND_BY_BOTH_TEXTS,
) -> str:
    """One line of a maigret ndjson report, with the fields the wrapper reads."""
    site_json: dict[str, object] = {"checkType": check.kind, "urlMain": f"https://{site}.example"}
    if check.presence:
        site_json["presenseStrs"] = ["profile"]
    if check.absence:
        site_json["absenceStrs"] = ["not found"]
    if check.similar:
        site_json["similarSearch"] = True
    status: dict[str, object] = {
        "username": username,
        "site_name": site,
        "url": f"https://{site.lower().replace(' ', '')}.example/{username}",
        "status": "Claimed",
        "ids": ids or {},
        "tags": [],
    }
    if confidence is not None:
        status["confidence"] = confidence
    row = {
        "username": username,
        "sitename": site,
        "url_user": status["url"],
        "status": status,
        "http_status": check.http_status,
        "is_similar": check.similar,
        "site": site_json,
    }
    return json.dumps(row) + "\n"


class FakeMaigret:
    """Stands in for maigret: records each call and writes a canned report per handle."""

    def __init__(
        self,
        reports: dict[str, str] | None = None,
        *,
        returncode: int = 0,
        stderr: bytes = b"",
        timed_out: bool = False,
    ) -> None:
        self.reports = reports or {}
        self.returncode = returncode
        self.stderr = stderr
        self.timed_out = timed_out
        self.calls: list[tuple[list[str], Path, float]] = []
        self.settings: list[str | None] = []

    def __call__(self, argv: Sequence[str], cwd: Path, timeout: float) -> wrapper.MaigretExit:
        self.calls.append((list(argv), cwd, timeout))
        settings = cwd / "settings.json"
        self.settings.append(settings.read_text() if settings.exists() else None)
        handle = argv[-1]
        if handle in self.reports:
            folder = Path(argv[argv.index("--folderoutput") + 1])
            folder.mkdir(parents=True)
            (folder / f"report_{handle}_ndjson.json").write_text(self.reports[handle])
        return wrapper.MaigretExit(self.returncode, self.stderr, timed_out=self.timed_out)


def output(stdin: str, tmp_path: Path, maigret: FakeMaigret | None = None, **env: str) -> str:
    """What the wrapper prints for `stdin`, with `ADAPTER_VERSION` and `env` set."""
    return printed(
        lambda container: wrapper.run(container, maigret=maigret or FakeMaigret()),
        stdin,
        {"ADAPTER_VERSION": VERSION, **env},
        tmp_path,
    )


def run_wrapper(
    stdin: str, tmp_path: Path, maigret: FakeMaigret, **env: str
) -> list[ContractRecord]:
    """Run the wrapper against a fake maigret and parse what it printed."""
    return [parse_record(line) for line in output(stdin, tmp_path, maigret, **env).splitlines()]


def replay(stdin: str, tmp_path: Path) -> list[ContractRecord]:
    """Run the wrapper over the recorded report and parse what it printed."""
    lines = output(stdin, tmp_path, ADAPTER_REPLAY=str(RECORDED)).splitlines()
    return [parse_record(line) for line in lines]


def entities(records: list[ContractRecord], entity_type: EntityType) -> dict[str, str]:
    return {
        r.ref: r.value for r in records if isinstance(r, EntityRecord) and r.type is entity_type
    }


def facts(records: list[ContractRecord]) -> dict[str, tuple[str, str]]:
    """Each `has_account_on` fact's platform, with its subject and profile URL."""
    platforms = entities(records, EntityType.PLATFORM)
    found = {}
    for r in records:
        if isinstance(r, RelationRecord) and r.type is RelationType.HAS_ACCOUNT_ON:
            assert isinstance(r.source, IdEndpoint)
            assert isinstance(r.target, RefEndpoint)
            found[platforms[r.target.ref]] = (str(r.source.id), str(r.attributes["profile_url"]))
    return found


def claims(records: list[ContractRecord]) -> dict[str, tuple[str, str, float]]:
    """Each claimed `has_account_on`'s platform, with its subject, URL and confidence."""
    platforms = entities(records, EntityType.PLATFORM)
    found = {}
    for r in records:
        if isinstance(r, ClaimRecord):
            relation = r.asserts
            assert isinstance(relation, ClaimedRelationRecord)
            assert relation.type is RelationType.HAS_ACCOUNT_ON
            assert isinstance(relation.source, IdEndpoint)
            assert isinstance(relation.target, RefEndpoint)
            found[platforms[relation.target.ref]] = (
                str(relation.source.id),
                str(relation.attributes["profile_url"]),
                r.confidence,
            )
    return found


def aliases(records: list[ContractRecord]) -> dict[str, str]:
    """Each Account with the input username it `uses_alias`."""
    accounts = entities(records, EntityType.ACCOUNT)
    found = {}
    for r in records:
        if isinstance(r, RelationRecord) and r.type is RelationType.USES_ALIAS:
            assert isinstance(r.source, RefEndpoint)
            assert isinstance(r.target, IdEndpoint)
            found[accounts[r.source.ref]] = str(r.target.id)
    assert sorted(found) == sorted(accounts.values())
    return found

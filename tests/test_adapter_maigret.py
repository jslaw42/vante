"""The maigret adapter's wrapper: maigret's ndjson reports to contract records (ADR-0020).

The wrapper runs inside the image, so these tests call it in-process: a fake stands in for
maigret, and recorded output is replayed from `tests/fixtures/maigret/`. `blue.jsonl` holds
lines of maigret 0.6.7's ndjson report for the handle `blue` over its top 500 sites, with the
personal profile fields and request headers removed and the account IDs replaced.
"""

import hashlib
import io
import json
import sys
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from adapters.maigret import wrapper
from vante.adapters.base import AdapterScope, InputEntity
from vante.adapters.images import PinnedImage
from vante.adapters.manifest import read_manifest_file
from vante.ingest import AdapterRunMetadata, ingest
from vante.schema import (
    CONTRACT_VERSION,
    AdapterInput,
    ArtifactRecord,
    ClaimedRelationRecord,
    ClaimRecord,
    ContractRecord,
    Entity,
    EntityRecord,
    EntityType,
    HeaderRecord,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    SubjectOutcomeRecord,
    parse_record,
)
from vante.store import AnalystInput, Store

FIXTURES = Path(__file__).parent / "fixtures" / "maigret"
RECORDED = FIXTURES / "blue.jsonl"
SMOKE = FIXTURES / "smoke.json"
SCHEMA = Path(__file__).parents[1] / "src" / "vante" / "schema" / "contract.schema.json"
VERSION = "0.6.7"
MANIFEST = Path(__file__).parents[1] / "adapters" / "maigret" / "manifest.toml"
IMAGE = PinnedImage(
    repository="ghcr.io/jslaw42/vante-adapter-maigret",
    tag=f"{VERSION}-0123456789ab",
    digest="sha256:" + "ab" * 32,
)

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


def report_line(
    username: str,
    site: str,
    *,
    ids: dict[str, object] | None = None,
    http_status: object = 200,
    check: str = "message",
    presence: bool = True,
    absence: bool = True,
    similar: bool = False,
    confidence: str | None = None,
) -> str:
    """One line of a maigret ndjson report, with the fields the wrapper reads."""
    site_json: dict[str, object] = {"checkType": check, "urlMain": f"https://{site}.example"}
    if presence:
        site_json["presenseStrs"] = ["profile"]
    if absence:
        site_json["absenceStrs"] = ["not found"]
    if similar:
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
        "http_status": http_status,
        "is_similar": similar,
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
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir(exist_ok=True)
    stdout = io.StringIO()
    wrapper.run(
        io.StringIO(stdin),
        stdout,
        env={"ADAPTER_VERSION": VERSION, **env},
        artifacts=artifacts,
        tmp=tmp_path,
        maigret=maigret or FakeMaigret(),
    )
    return stdout.getvalue()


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


def test_the_output_starts_with_a_header_naming_maigret_and_the_image_version(
    tmp_path: Path,
) -> None:
    records = replay(adapter_input(("e1", "blue")), tmp_path)

    assert records[0] == HeaderRecord.model_validate(
        {"contract_version": "1.2", "adapter": {"name": "maigret", "version": VERSION}}
    )


def test_the_raw_report_is_kept_as_an_artifact(tmp_path: Path) -> None:
    records = replay(adapter_input(("e1", "blue")), tmp_path)

    [artifact] = [r for r in records if isinstance(r, ArtifactRecord)]
    raw = RECORDED.read_bytes()
    assert artifact == ArtifactRecord(
        sha256=hashlib.sha256(raw).hexdigest(),
        path="maigret.jsonl",
        media_type="application/x-ndjson",
    )
    assert (tmp_path / "artifacts" / "maigret.jsonl").read_bytes() == raw


def test_a_high_confidence_profile_is_a_has_account_on_fact_with_its_profile_url(
    tmp_path: Path,
) -> None:
    records = replay(adapter_input(("e1", "blue")), tmp_path)

    assert facts(records) == {platform: ("e1", url) for platform, url in HIGH.items()}


def test_a_medium_confidence_profile_is_the_same_relation_as_a_claim_at_0_6(
    tmp_path: Path,
) -> None:
    records = replay(adapter_input(("e1", "blue")), tmp_path)

    assert claims(records) == {platform: ("e1", url, 0.6) for platform, url in MEDIUM.items()}
    assert all(
        r.rationale.startswith("The maigret adapter rated")
        for r in records
        if isinstance(r, ClaimRecord)
    )


def test_low_confidence_and_similar_name_profiles_stay_in_the_artifact_only(
    tmp_path: Path,
) -> None:
    records = replay(adapter_input(("e1", "blue")), tmp_path)

    assert sorted(entities(records, EntityType.PLATFORM).values()) == sorted([*HIGH, *MEDIUM])
    raw = RECORDED.read_text()
    for left_out in ("dev.to", "tilda.ws", "vgtimes", "flickr", "vimeo", "stackoverflow"):
        assert left_out in raw


def test_a_stable_id_adds_an_account_that_uses_the_username_as_alias(tmp_path: Path) -> None:
    records = replay(adapter_input(("e1", "blue")), tmp_path)

    assert aliases(records) == dict.fromkeys(ACCOUNTS, "e1")


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    project = tmp_path / "project"
    project.mkdir()
    async with await Store.open(project) as store:
        async with store.write() as tx:
            await tx.add_investigation("acme")
        yield store


async def seed(store: Store, value: str) -> InputEntity:
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput("acme", f"seed {value}"))
        stored = await tx.upsert_entity(
            Entity(type=EntityType.USERNAME, value=value), evidence=evidence
        )
    return InputEntity(id=stored.id, type=EntityType.USERNAME, value=value)


def metadata(inputs: list[InputEntity]) -> AdapterRunMetadata:
    now = datetime.now(UTC)
    return AdapterRunMetadata(
        manifest=read_manifest_file(MANIFEST).adapter_manifest("maigret", IMAGE),
        inputs=inputs,
        investigation="acme",
        started_at=now,
        ended_at=now,
        command="docker run … maigret",
        egress="direct",
        endpoint=None,
        image_digest=IMAGE.digest,
        exit_status=0,
    )


async def test_the_records_pass_ingest_into_a_store(store: Store, tmp_path: Path) -> None:
    inputs = [await seed(store, "blue")]
    records = replay(adapter_input((str(inputs[0].id), "blue")), tmp_path)

    summary = await ingest(store, metadata(inputs), records, artifact_dir=tmp_path / "artifacts")

    assert len(summary.new_entities) == len(HIGH) + len(MEDIUM) + len(ACCOUNTS)
    blue = inputs[0].id
    on = [
        (await store.get_entity(relation.target)).value
        for relation in await store.relations_of(blue)
        if relation.type is RelationType.HAS_ACCOUNT_ON
    ]
    assert sorted(on) == sorted(HIGH)
    alias_of = [
        (await store.get_entity(relation.source)).value
        for relation in await store.relations_of(blue)
        if relation.type is RelationType.USES_ALIAS
    ]
    assert sorted(alias_of) == sorted(ACCOUNTS)


async def test_a_failed_subjects_outcome_passes_ingest(store: Store, tmp_path: Path) -> None:
    inputs = [await seed(store, "blue"), await seed(store, "red")]
    maigret = FakeMaigret({"blue": report_line("blue", "GitHub", ids={"uid": "1"})})

    records = run_wrapper(adapter_input(*((str(i.id), i.value) for i in inputs)), tmp_path, maigret)
    summary = await ingest(store, metadata(inputs), records, artifact_dir=tmp_path / "artifacts")

    assert summary.outcomes == (SubjectOutcomeRecord(subject=inputs[1].id, status="failed"),)


def test_the_manifest_takes_usernames_to_platforms_and_accounts_passively() -> None:
    manifest = read_manifest_file(MANIFEST)

    assert manifest.accepts == [EntityType.USERNAME]
    assert manifest.produces == [EntityType.PLATFORM, EntityType.ACCOUNT]
    assert (manifest.scope, manifest.batch, manifest.proxy) == (AdapterScope.PASSIVE, True, True)
    assert manifest.required_keys == []


def test_maigret_searches_each_username_alone_over_the_baked_in_top_500_sites(
    tmp_path: Path,
) -> None:
    maigret = FakeMaigret()

    output(adapter_input(("e1", "@Blue"), ("e2", "-red")), tmp_path, maigret)

    argvs = [argv for argv, _, _ in maigret.calls]
    assert [argv[-2:] for argv in argvs] == [["--", "Blue"], ["--", "-red"]]
    for argv in argvs:
        assert argv[0] == "/opt/maigret/bin/maigret"
        assert {"--no-autoupdate", "--no-recursion"} <= set(argv)
        assert argv[argv.index("--top-sites") + 1] == "500"
        assert argv[argv.index("--json") + 1] == "ndjson"


def test_the_top_sites_setting_sets_how_many_sites_maigret_checks(tmp_path: Path) -> None:
    maigret = FakeMaigret()

    output(adapter_input(("e1", "blue"), settings={"top_sites": 50}), tmp_path, maigret)

    [(argv, _, _)] = maigret.calls
    assert argv[argv.index("--top-sites") + 1] == "50"


@pytest.mark.parametrize(
    "settings",
    [
        {"top_sites": 0},
        {"top_sites": -1},
        {"top_sites": 1.5},
        {"top_sites": True},
        {"top_sites": "500"},
        {"timeout_seconds": 0},
        {"timeout_seconds": "60"},
    ],
)
def test_invalid_settings_are_refused_before_maigret_runs(
    tmp_path: Path, settings: dict[str, object]
) -> None:
    maigret = FakeMaigret()

    with pytest.raises(wrapper.WrapperError, match="must be a positive"):
        output(adapter_input(("e1", "blue"), settings=settings), tmp_path, maigret)
    assert maigret.calls == []


def test_each_username_gets_an_equal_share_of_the_time_left(tmp_path: Path) -> None:
    maigret = FakeMaigret()

    output(
        adapter_input(("e1", "blue"), ("e2", "red"), settings={"timeout_seconds": 215}),
        tmp_path,
        maigret,
    )

    # The first search returned at once, so the second gets all that is left.
    budgets = [timeout for _, _, timeout in maigret.calls]
    assert budgets[0] == pytest.approx(107.5, abs=1)
    assert budgets[1] == pytest.approx(215, abs=1)


@pytest.mark.parametrize("scheme", ["http", "https", "socks5", "socks5h"])
def test_the_proxy_reaches_maigret_through_its_settings_file_never_its_argv(
    tmp_path: Path, scheme: str
) -> None:
    proxy = f"{scheme}://user:secret@10.0.0.1:1080"
    maigret = FakeMaigret()

    output(adapter_input(("e1", "blue")), tmp_path, maigret, ADAPTER_PROXY=proxy)

    [(argv, _, _)] = maigret.calls
    assert not any("secret" in arg for arg in argv)
    assert maigret.settings == [json.dumps({"proxy_url": proxy})]


def test_without_a_proxy_maigret_gets_no_settings_file(tmp_path: Path) -> None:
    maigret = FakeMaigret()

    output(adapter_input(("e1", "blue")), tmp_path, maigret)

    assert maigret.settings == [None]


@pytest.mark.parametrize(
    "proxy",
    ["ftp://user:secret@proxy:21", "http://user:secret@:8080", "http://user:secret@h:99999"],
)
def test_an_invalid_proxy_is_refused_without_leaking_credentials(
    tmp_path: Path, proxy: str
) -> None:
    with pytest.raises(wrapper.WrapperError) as caught:
        output(adapter_input(("e1", "blue")), tmp_path, FakeMaigret(), ADAPTER_PROXY=proxy)

    assert "secret" not in str(caught.value)


def test_each_username_maps_to_its_own_input(tmp_path: Path) -> None:
    maigret = FakeMaigret(
        {
            "blue": report_line("blue", "GitHub", ids={"uid": "1"}),
            "red": report_line("red", "GitHub", ids={"uid": "2"}),
        }
    )

    records = run_wrapper(adapter_input(("e1", "blue"), ("e2", "red")), tmp_path, maigret)

    assert aliases(records) == {"github:1": "e1", "github:2": "e2"}
    assert list(entities(records, EntityType.PLATFORM).values()) == ["github"]
    pairs = [
        (str(r.source.id), r.target)
        for r in records
        if isinstance(r, RelationRecord)
        and r.type is RelationType.HAS_ACCOUNT_ON
        and isinstance(r.source, IdEndpoint)
    ]
    assert [subject for subject, _ in pairs] == ["e1", "e2"]


def test_a_username_maigret_leaves_no_report_for_is_a_failed_subject(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    maigret = FakeMaigret({"blue": report_line("blue", "GitHub")}, returncode=0)

    records = run_wrapper(adapter_input(("e1", "blue"), ("e2", "re#d")), tmp_path, maigret)

    assert [r for r in records if isinstance(r, SubjectOutcomeRecord)] == [
        SubjectOutcomeRecord.model_validate({"subject": "e2", "status": "failed"})
    ]
    assert list(facts(records)) == ["github"]
    assert "maigret left no report for 're#d'" in capsys.readouterr().err


def test_a_timed_out_search_is_a_failed_subject(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # maigret writes a username's report only when its search is done, so a search killed at
    # its deadline has none; whatever is in the folder isn't the finished report.
    maigret = FakeMaigret({"blue": report_line("blue", "GitHub")}, timed_out=True)

    records = run_wrapper(adapter_input(("e1", "blue")), tmp_path, maigret)

    assert [r for r in records if isinstance(r, SubjectOutcomeRecord)] == [
        SubjectOutcomeRecord.model_validate({"subject": "e1", "status": "failed"})
    ]
    assert facts(records) == {}
    assert "maigret timed out on 'blue'" in capsys.readouterr().err


def test_maigrets_stderr_is_relayed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    maigret = FakeMaigret(stderr=b"WARNING: a site timed out\n")

    output(adapter_input(("e1", "blue")), tmp_path, maigret)

    assert "WARNING: a site timed out" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("line", "graded"),
    [
        (report_line("blue", "S", ids={"fullname": "x"}, check="status_code"), "high"),
        (report_line("blue", "S", presence=True, absence=True), "high"),
        (report_line("blue", "S", absence=False), "medium"),
        (report_line("blue", "S", check="response_url"), "medium"),
        (report_line("blue", "S", check="status_code"), "low"),
        (report_line("blue", "S", presence=False), "low"),
        (report_line("blue", "S", http_status=404), "low"),
        (report_line("blue", "S", http_status=""), "low"),
        (report_line("blue", "S", confidence="medium", ids={"uid": "1"}), "medium"),
        (report_line("blue", "S", confidence="high", check="status_code"), "high"),
        (report_line("blue", "S", confidence="low"), "low"),
    ],
)
def test_confidence_follows_maigrets_rule_or_its_own_rating(
    tmp_path: Path, line: str, graded: str
) -> None:
    records = run_wrapper(adapter_input(("e1", "blue")), tmp_path, FakeMaigret({"blue": line}))

    found = "high" if facts(records) else "medium" if claims(records) else "low"
    assert found == graded


def test_a_similar_name_search_is_never_recorded_whatever_its_confidence(
    tmp_path: Path,
) -> None:
    line = report_line("blue", "S", similar=True, ids={"uid": "1"}, confidence="high")

    records = run_wrapper(adapter_input(("e1", "blue")), tmp_path, FakeMaigret({"blue": line}))

    assert [r.kind for r in records] == ["header", "artifact"]


@pytest.mark.parametrize(
    ("site", "platform"),
    [
        ("GitHub", "github"),
        ("Lemmy World", "lemmy-world"),
        ("{username}.tilda.ws", "tilda.ws"),
        ("Vgtimes/Games", "vgtimes-games"),
        ("Steam (Group)", "steam-group"),
        ("osu!", "osu"),
        ("Mstdn.social", "mstdn.social"),
        ("Café", "cafe"),
    ],
)
def test_a_sites_name_becomes_a_platform_name_vante_takes(
    tmp_path: Path, site: str, platform: str
) -> None:
    line = report_line("blue", site, ids={"uid": "7"})

    records = run_wrapper(adapter_input(("e1", "blue")), tmp_path, FakeMaigret({"blue": line}))

    assert list(facts(records)) == [platform]
    assert list(aliases(records)) == [f"{platform}:7"]


def test_a_site_whose_name_has_no_usable_characters_is_left_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    line = report_line("blue", "知乎")

    records = run_wrapper(adapter_input(("e1", "blue")), tmp_path, FakeMaigret({"blue": line}))

    assert [r.kind for r in records] == ["header", "artifact"]
    assert "left out the '知乎' profile" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("ids", "account"),
    [
        ({"uid": "42", "gaia_id": "9"}, "site:42"),
        ({"gaia_id": "9"}, "google:9"),
        ({"steam_id": 76561199085069144}, "steam:76561199085069144"),
        ({"fullname": "Blue", "owner_uuid": "u"}, None),
        ({"uid": "has space"}, None),
        ({"uid": True}, None),
        ({"uid": ""}, None),
    ],
)
def test_only_a_stable_account_id_makes_an_account(
    tmp_path: Path, ids: dict[str, object], account: str | None
) -> None:
    line = report_line("blue", "Site", ids=ids)

    records = run_wrapper(adapter_input(("e1", "blue")), tmp_path, FakeMaigret({"blue": line}))

    assert list(facts(records)) == ["site"]
    assert list(aliases(records)) == ([] if account is None else [account])


def test_a_platform_found_twice_is_one_fact_when_either_is_high_confidence(
    tmp_path: Path,
) -> None:
    report = report_line("blue", "Site", absence=False) + report_line("blue", "site")

    records = run_wrapper(adapter_input(("e1", "blue")), tmp_path, FakeMaigret({"blue": report}))

    assert list(entities(records, EntityType.PLATFORM).values()) == ["site"]
    assert list(facts(records)) == ["site"]
    assert claims(records) == {}


def test_input_the_wrapper_cant_take_is_refused_before_maigret_runs(tmp_path: Path) -> None:
    maigret = FakeMaigret()
    stdin = json.dumps(
        {
            "contract_version": "1.2",
            "inputs": [{"id": "e1", "type": "email", "value": "blue@example.com"}],
            "settings": {},
        }
    )

    with pytest.raises(wrapper.WrapperError, match="maigret takes usernames, not email"):
        output(stdin, tmp_path, maigret)
    with pytest.raises(wrapper.WrapperError, match="invalid input username"):
        output(adapter_input(("e1", "a b")), tmp_path, maigret)
    with pytest.raises(wrapper.WrapperError, match=r"contract version 2\.0 isn't supported"):
        output(stdin.replace('"1.2"', '"2.0"'), tmp_path, maigret)
    assert maigret.calls == []


@pytest.mark.parametrize(
    "report",
    [
        "not json\n",
        '["a list"]\n',
        report_line("someone-else", "GitHub"),
    ],
)
def test_output_that_isnt_maigrets_report_fails_the_wrapper(tmp_path: Path, report: str) -> None:
    with pytest.raises(wrapper.WrapperError, match="unexpected maigret output on line 1"):
        run_wrapper(adapter_input(("e1", "blue")), tmp_path, FakeMaigret({"blue": report}))


def test_missing_replay_file_raises_wrapper_error(tmp_path: Path) -> None:
    with pytest.raises(wrapper.WrapperError, match="could not read ADAPTER_REPLAY"):
        output(adapter_input(("e1", "blue")), tmp_path, ADAPTER_REPLAY=str(tmp_path / "none"))


def test_a_missing_adapter_version_is_refused(tmp_path: Path) -> None:
    with pytest.raises(wrapper.WrapperError, match="ADAPTER_VERSION isn't set"):
        wrapper.run(
            io.StringIO(adapter_input(("e1", "blue"))),
            io.StringIO(),
            env={},
            artifacts=tmp_path,
            tmp=tmp_path,
            maigret=FakeMaigret(),
        )


def test_the_real_runner_kills_maigret_at_its_deadline(tmp_path: Path) -> None:
    result = wrapper._exec_maigret(
        [sys.executable, "-c", "import time; time.sleep(30)"], tmp_path, 0.5
    )

    assert result.timed_out


def test_the_real_runner_returns_maigrets_exit_status_and_stderr(tmp_path: Path) -> None:
    result = wrapper._exec_maigret(
        [sys.executable, "-c", "import sys; sys.stderr.write('x'); sys.exit(3)"], tmp_path, 10.0
    )

    assert result == wrapper.MaigretExit(3, b"x")


def test_the_image_smoke_test_replays_into_records_the_committed_schema_accepts(
    tmp_path: Path,
) -> None:
    # .github/workflows/images.yml runs the image on the same fixture and checks the same.
    smoke = json.loads(SMOKE.read_text())
    stdin = AdapterInput.model_validate(smoke["input"]).model_dump_json()

    printed = output(stdin, tmp_path, ADAPTER_REPLAY=str(FIXTURES / smoke["replay"]))

    validator = Draft202012Validator(json.loads(SCHEMA.read_text()))
    lines = [json.loads(line) for line in printed.splitlines()]
    assert [error.message for line in lines for error in validator.iter_errors(line)] == []
    assert [line["kind"] for line in lines].count("entity") == len(HIGH) + len(MEDIUM) + len(
        ACCOUNTS
    )


def test_proxy_diagnostics_cannot_put_credentials_in_the_stderr_artifact(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proxy = "http://user:secret@proxy:8080"
    maigret = FakeMaigret(stderr=f"Failed to connect to {proxy}".encode())

    output(adapter_input(("e1", "blue")), tmp_path, maigret, ADAPTER_PROXY=proxy)

    assert "secret" not in capsys.readouterr().err


@pytest.mark.parametrize("status", ["Unknown", "Available", "Illegal"])
def test_only_claimed_profiles_count_even_with_a_stable_id(tmp_path: Path, status: str) -> None:
    line = report_line("blue", "Site", ids={"uid": "42"}).replace("Claimed", status)

    records = run_wrapper(adapter_input(("e1", "blue")), tmp_path, FakeMaigret({"blue": line}))

    assert [r.kind for r in records] == ["header", "artifact"]

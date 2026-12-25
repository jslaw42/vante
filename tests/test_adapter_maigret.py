"""The maigret adapter's wrapper: maigret's ndjson reports to contract records (ADR-0020).

The wrapper runs inside the image, so these tests call it in-process: a fake stands in for
maigret, and recorded output is replayed from `tests/fixtures/maigret/`. `blue.jsonl` holds
lines of maigret 0.6.7's ndjson report for the handle `blue` over its top 500 sites, with the
personal profile fields and request headers removed and the account IDs replaced.
"""

import hashlib
import io
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_maigret import (
    ACCOUNTS,
    FIXTURES,
    HIGH,
    MEDIUM,
    RECORDED,
    VERSION,
    FakeMaigret,
    SiteCheck,
    adapter_input,
    aliases,
    claims,
    entities,
    facts,
    output,
    replay,
    report_line,
    run_wrapper,
)
from jsonschema import Draft202012Validator

from adapters.maigret import wrapper
from adapters.shared.contract import Container
from vante.adapters.base import AdapterScope, InputEntity
from vante.adapters.images import PinnedImage
from vante.adapters.manifest import read_manifest_file
from vante.ingest import AdapterRunMetadata, ingest
from vante.schema import (
    AdapterInput,
    ArtifactRecord,
    ClaimRecord,
    Entity,
    EntityType,
    HeaderRecord,
    IdEndpoint,
    RelationRecord,
    RelationType,
    SubjectOutcomeRecord,
)
from vante.store import AnalystInput, Store

SMOKE = FIXTURES / "smoke.json"
SCHEMA = Path(__file__).parents[1] / "src" / "vante" / "schema" / "contract.schema.json"
MANIFEST = Path(__file__).parents[1] / "adapters" / "maigret" / "manifest.toml"
IMAGE = PinnedImage(
    repository="ghcr.io/jslaw42/vante-adapter-maigret",
    tag=f"{VERSION}-0123456789ab",
    digest="sha256:" + "ab" * 32,
)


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


@pytest.mark.parametrize(
    ("line", "graded"),
    [
        (
            report_line("blue", "S", ids={"fullname": "x"}, check=SiteCheck(kind="status_code")),
            "high",
        ),
        (report_line("blue", "S", check=SiteCheck(presence=True, absence=True)), "high"),
        (report_line("blue", "S", check=SiteCheck(absence=False)), "medium"),
        (report_line("blue", "S", check=SiteCheck(kind="response_url")), "medium"),
        (report_line("blue", "S", check=SiteCheck(kind="status_code")), "low"),
        (report_line("blue", "S", check=SiteCheck(presence=False)), "low"),
        (report_line("blue", "S", check=SiteCheck(http_status=404)), "low"),
        (report_line("blue", "S", check=SiteCheck(http_status="")), "low"),
        (report_line("blue", "S", confidence="medium", ids={"uid": "1"}), "medium"),
        (report_line("blue", "S", confidence="high", check=SiteCheck(kind="status_code")), "high"),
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
    line = report_line(
        "blue", "S", ids={"uid": "1"}, confidence="high", check=SiteCheck(similar=True)
    )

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
    report = report_line("blue", "Site", check=SiteCheck(absence=False)) + report_line(
        "blue", "site"
    )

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
            Container(
                io.StringIO(adapter_input(("e1", "blue"))), io.StringIO(), {}, tmp_path, tmp_path
            ),
            maigret=FakeMaigret(),
        )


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


@pytest.mark.parametrize("status", ["Unknown", "Available", "Illegal"])
def test_only_claimed_profiles_count_even_with_a_stable_id(tmp_path: Path, status: str) -> None:
    line = report_line("blue", "Site", ids={"uid": "42"}).replace("Claimed", status)

    records = run_wrapper(adapter_input(("e1", "blue")), tmp_path, FakeMaigret({"blue": line}))

    assert [r.kind for r in records] == ["header", "artifact"]

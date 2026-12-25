"""The user-scanner adapter's wrapper: user-scanner's JSON results to contract records.

The wrapper runs inside the image, so these tests call it in-process: a fake stands in for
the user-scanner CLI, and recorded output is replayed from `tests/fixtures/user-scanner/`.
"""

import hashlib
import io
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_user_scanner import (
    ADAPTER,
    ALLOWED,
    ALLOWLIST,
    JANE,
    NOBODY,
    SITE_NAMES,
    VERSION,
    FakeScanner,
    accounts_on,
    adapter_input,
    output,
    registered,
    result,
    run_wrapper,
    wrapper,
)
from jsonschema import Draft202012Validator
from wrapper_support import Clock, outcomes

from adapters.shared.contract import Container
from user_scanner.allowlist import read_allowlist, site_name
from vante.adapters.base import AdapterScope, InputEntity
from vante.adapters.images import PinnedImage
from vante.adapters.manifest import read_manifest_file
from vante.ingest import AdapterRunMetadata, ingest
from vante.schema import (
    CONTRACT_VERSION,
    AdapterInput,
    ArtifactRecord,
    ContractRecord,
    Entity,
    EntityRecord,
    EntityType,
    HeaderRecord,
    RelationType,
    parse_record,
)
from vante.schema.entities import normalize_platform
from vante.store import AnalystInput, Store

FIXTURES = Path(__file__).parent / "fixtures" / "user-scanner"
RECORDED = FIXTURES / "example.json"
SMOKE = FIXTURES / "smoke.json"
SCHEMA = Path(__file__).parents[1] / "src" / "vante" / "schema" / "contract.schema.json"
MANIFEST = ADAPTER / "manifest.toml"
IMAGE = PinnedImage(
    repository="ghcr.io/jslaw42/vante-adapter-user-scanner",
    tag=f"{VERSION}-0123456789ab",
    digest="sha256:" + "ab" * 32,
)


def replay(stdin: str, tmp_path: Path) -> list[ContractRecord]:
    """Run the wrapper over the recorded user-scanner output and parse what it printed."""
    lines = output(stdin, tmp_path, ADAPTER_REPLAY=str(RECORDED)).splitlines()
    return [parse_record(line) for line in lines]


def recorded_input() -> str:
    return adapter_input(("e1", JANE), ("e2", NOBODY))


def test_the_output_starts_with_a_header_naming_user_scanner_and_the_image_version(
    tmp_path: Path,
) -> None:
    records = replay(recorded_input(), tmp_path)

    assert records[0] == HeaderRecord.model_validate(
        {"contract_version": "1.2", "adapter": {"name": "user-scanner", "version": VERSION}}
    )


def test_the_raw_output_is_kept_as_an_artifact(tmp_path: Path) -> None:
    records = replay(recorded_input(), tmp_path)

    [artifact] = [r for r in records if isinstance(r, ArtifactRecord)]
    raw = RECORDED.read_bytes()
    assert artifact == ArtifactRecord(
        sha256=hashlib.sha256(raw).hexdigest(),
        path="user-scanner.json",
        media_type="application/json",
    )
    assert (tmp_path / "artifacts" / "user-scanner.json").read_bytes() == raw


def test_each_registered_platform_is_a_platform_the_email_has_an_account_on(tmp_path: Path) -> None:
    records = replay(recorded_input(), tmp_path)

    assert accounts_on(records) == [
        ("e1", "github", {}),
        ("e1", "gravatar", {}),
        ("e1", "dropbox", {}),
        ("e1", "tatadigital", {"masked_phone": "******4321"}),
        ("e1", "allen", {"masked_phone": "+91******4321"}),
    ]


def test_masked_recovery_hints_are_the_only_details_kept_on_the_relation(
    tmp_path: Path,
) -> None:
    records = replay(recorded_input(), tmp_path)

    # Gravatar's bio, GitHub's login and Tata's flags are untrusted or beside the point: they
    # stay in the artifact (ADR-0034).
    kept = [attributes for _, _, attributes in accounts_on(records) if attributes]
    assert kept == [{"masked_phone": "******4321"}, {"masked_phone": "+91******4321"}]
    assert all(not r.attributes for r in records if isinstance(r, EntityRecord)), (
        "entities carry no attributes from the tool"
    )


def test_an_exposed_account_id_is_an_account_the_email_registered(tmp_path: Path) -> None:
    records = replay(recorded_input(), tmp_path)

    assert registered(records) == [("e1", "github:9919991")]


def test_a_subject_left_rate_limited_is_reported_while_its_answers_still_count(
    tmp_path: Path,
) -> None:
    records = replay(recorded_input(), tmp_path)

    # The recording has X rate limited for the second address, which no other module found.
    assert outcomes(records) == {"e2": "rate_limited"}


async def seed(store: Store, value: str) -> InputEntity:
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput("acme", f"seed {value}"))
        stored = await tx.upsert_entity(
            Entity(type=EntityType.EMAIL, value=value), evidence=evidence
        )
    return InputEntity(id=stored.id, type=EntityType.EMAIL, value=value)


async def test_the_records_pass_ingest_into_a_store(store: Store, tmp_path: Path) -> None:
    inputs = [await seed(store, JANE), await seed(store, NOBODY)]
    records = replay(adapter_input(*((str(i.id), i.value) for i in inputs)), tmp_path)
    now = datetime.now(UTC)
    run = AdapterRunMetadata(
        manifest=read_manifest_file(MANIFEST).adapter_manifest("user-scanner", IMAGE),
        inputs=inputs,
        investigation="acme",
        started_at=now,
        ended_at=now,
        command="docker run … user-scanner",
        egress="direct",
        endpoint=None,
        image_digest=IMAGE.digest,
        exit_status=0,
    )

    summary = await ingest(store, run, records, artifact_dir=tmp_path / "artifacts")

    assert len(summary.new_entities) == 6
    assert [(str(o.subject), o.status) for o in summary.outcomes] == [
        (str(inputs[1].id), "rate_limited")
    ]
    jane = inputs[0].id
    relations = await store.relations_of(jane)
    on = sorted(
        [
            (await store.get_entity(r.target)).value
            for r in relations
            if r.type is RelationType.HAS_ACCOUNT_ON
        ]
    )
    assert on == ["allen", "dropbox", "github", "gravatar", "tatadigital"]
    [account] = [r for r in relations if r.type is RelationType.REGISTERED]
    assert (await store.get_entity(account.target)).value == "github:9919991"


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
    assert [line["kind"] for line in lines].count("entity") == 6


def test_replayed_output_for_an_address_that_isnt_an_input_fails_the_wrapper(
    tmp_path: Path,
) -> None:
    with pytest.raises(wrapper.WrapperError, match="isn't an input"):
        replay(adapter_input(("e1", JANE)), tmp_path)


def test_missing_replay_file_raises_wrapper_error(tmp_path: Path) -> None:
    with pytest.raises(wrapper.WrapperError, match="ADAPTER_REPLAY"):
        output(recorded_input(), tmp_path, ADAPTER_REPLAY=str(tmp_path / "missing.json"))


def test_unwritable_artifacts_path_raises_wrapper_error(tmp_path: Path) -> None:
    not_a_dir = tmp_path / "artifacts-file"
    not_a_dir.write_text("occupied")

    with pytest.raises(wrapper.WrapperError, match="/artifacts"):
        wrapper.run(
            Container(
                io.StringIO(recorded_input()),
                io.StringIO(),
                {"ADAPTER_VERSION": VERSION, "ADAPTER_REPLAY": str(RECORDED)},
                not_a_dir,
                tmp_path,
            ),
            clock=Clock(),
        )


def test_the_manifest_takes_emails_to_platforms_and_accounts_passively_behind_a_proxy() -> None:
    manifest = read_manifest_file(MANIFEST)

    assert manifest.accepts == [EntityType.EMAIL]
    assert manifest.produces == [EntityType.PLATFORM, EntityType.ACCOUNT]
    assert (manifest.scope, manifest.batch, manifest.proxy) == (AdapterScope.PASSIVE, True, True)
    assert manifest.required_keys == []


def test_the_allowlist_names_each_module_with_a_platform_vante_takes() -> None:
    allowlist = read_allowlist(ALLOWLIST)

    assert list(allowlist) == ALLOWED
    for module in allowlist.values():
        assert normalize_platform(module.platform) == module.platform
    assert allowlist["x"].platform == "twitter"
    assert allowlist["github"].account_id == "user_id"
    assert allowlist["dropbox"].flags == {"exists_as_recovery_email": "recovery_address"}


def test_every_allowlist_entry_says_it_awaits_the_inbox_check() -> None:
    text = ALLOWLIST.read_text()

    for module in ALLOWED:
        entry = text[: text.index(f"[{module}]")].rsplit("\n\n", 1)[-1]
        assert "Inbox check: pending (#204)" in entry, module


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("[github]\n", "platform"),
        ('[github]\nplatform = "GitHub!"\n', "platform"),
        ('["../x"]\nplatform = "x"\n', "module"),
        ('[github]\nplatform = "github"\nsecret = true\n', "secret"),
        ('[github]\nplatform = "github"\nhints = { phone = 3 }\n', "hints"),
        ('[github]\nplatform = "github"\nflags = { found = "Not An Attribute" }\n', "flags"),
        ("not toml [", "TOML"),
    ],
)
def test_an_allowlist_the_wrapper_cant_read_fails_the_wrapper(
    tmp_path: Path, text: str, problem: str
) -> None:
    allowlist = tmp_path / "allowlist.toml"
    allowlist.write_text(text)

    with pytest.raises(wrapper.WrapperError, match=problem):
        read_allowlist(allowlist)


def test_site_names_follow_user_scanners_own_naming() -> None:
    assert {module: site_name(module) for module in SITE_NAMES} == SITE_NAMES


def test_a_found_account_id_from_a_live_run_is_recorded(tmp_path: Path) -> None:
    def github_finds_jane(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [
            result(m, email, "Registered", extra={"user_id": 42, "login": "jd"})
            if m == "github"
            else result(m, email)
            for m in modules
        ]

    records = run_wrapper(adapter_input(("e7", JANE)), tmp_path, FakeScanner(github_finds_jane))

    assert accounts_on(records) == [("e7", "github", {})]
    assert registered(records) == [("e7", "github:42")]
    assert outcomes(records) == {}


@pytest.mark.parametrize("account_id", [True, "", "has space", "a\x1bb", None, 1.5])
def test_an_account_id_vante_couldnt_take_is_left_out(
    tmp_path: Path, account_id: object, capsys: pytest.CaptureFixture[str]
) -> None:
    def odd_id(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [
            result(m, email, "Registered", extra={"user_id": account_id})
            if m == "github"
            else result(m, email)
            for m in modules
        ]

    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, FakeScanner(odd_id))

    assert accounts_on(records) == [("e1", "github", {})]
    assert registered(records) == []
    if account_id is not None:
        assert "left out github's account ID" in capsys.readouterr().err


def test_an_address_that_is_only_a_recovery_address_is_marked_on_the_relation(
    tmp_path: Path,
) -> None:
    # Dropbox reports an address that is only some account's recovery address as registered.
    def dropbox(email: str, modules: list[str]) -> list[dict[str, object]]:
        extra: dict[str, object] = (
            {"exists_as_recovery_email": True}
            if email == NOBODY
            else {"exists_as_recovery_email": False, "has_passkey": True}
        )
        return [
            result(m, email, "Registered", extra=extra) if m == "dropbox" else result(m, email)
            for m in modules
        ]

    records = run_wrapper(
        adapter_input(("e1", JANE), ("e2", NOBODY)), tmp_path, FakeScanner(dropbox)
    )

    assert accounts_on(records) == [
        ("e1", "dropbox", {}),
        ("e2", "dropbox", {"recovery_address": True}),
    ]


@pytest.mark.parametrize("phone", ["+919876543210", "9876543210", "unknown", "*" * 65, 4321])
def test_a_hint_that_isnt_masked_is_left_out(
    tmp_path: Path, phone: object, capsys: pytest.CaptureFixture[str]
) -> None:
    def allen(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [
            result(m, email, "Registered", extra={"phone": phone})
            if m == "allen"
            else result(m, email)
            for m in modules
        ]

    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, FakeScanner(allen))

    assert accounts_on(records) == [("e1", "allen", {})]
    assert "left out allen's 'phone'" in capsys.readouterr().err


@pytest.mark.parametrize("phone", ["+91******4321", "98XXXXXX21", "98\u2022\u2022\u2022\u202221"])
def test_a_masked_hint_is_kept(tmp_path: Path, phone: str) -> None:
    def allen(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [
            result(m, email, "Registered", extra={"phone": phone})
            if m == "allen"
            else result(m, email)
            for m in modules
        ]

    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, FakeScanner(allen))

    assert accounts_on(records) == [("e1", "allen", {"masked_phone": phone})]


def test_a_platform_found_for_two_emails_is_one_platform_entity(tmp_path: Path) -> None:
    def everyone_on_dropbox(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [
            result(m, email, "Registered" if m == "dropbox" else "Not Registered") for m in modules
        ]

    records = run_wrapper(
        adapter_input(("e1", JANE), ("e2", NOBODY)), tmp_path, FakeScanner(everyone_on_dropbox)
    )

    platforms = [r for r in records if isinstance(r, EntityRecord)]
    assert [p.value for p in platforms] == ["dropbox"]
    assert accounts_on(records) == [("e1", "dropbox", {}), ("e2", "dropbox", {})]


def test_the_artifact_of_a_live_run_holds_every_result_of_every_call(tmp_path: Path) -> None:
    records = run_wrapper(adapter_input(("e1", JANE), ("e2", NOBODY)), tmp_path, FakeScanner())

    [artifact] = [r for r in records if isinstance(r, ArtifactRecord)]
    raw = (tmp_path / "artifacts" / artifact.path).read_bytes()
    assert artifact.sha256 == hashlib.sha256(raw).hexdigest()
    kept = json.loads(raw)
    assert [r["email"] for r in kept] == [JANE] * len(ALLOWED) + [NOBODY] * len(ALLOWED)


def test_input_that_isnt_an_email_is_refused(tmp_path: Path) -> None:
    stdin = json.dumps(
        {
            "contract_version": CONTRACT_VERSION,
            "inputs": [{"id": "e1", "type": "domain", "value": "example.com"}],
            "settings": {},
        }
    )

    with pytest.raises(wrapper.WrapperError, match="takes emails, not domain"):
        output(stdin, tmp_path)


@pytest.mark.parametrize(
    "stdin",
    [
        "not json",
        json.dumps({"contract_version": "2.0", "inputs": [], "settings": {}}),
        json.dumps({"contract_version": "1.2", "inputs": [{"id": "e1"}], "settings": {}}),
    ],
)
def test_stdin_that_isnt_a_supported_adapter_input_is_refused(tmp_path: Path, stdin: str) -> None:
    with pytest.raises(wrapper.WrapperError):
        output(stdin, tmp_path)


@pytest.mark.parametrize("timeout", [0, -1, True, "60", float("inf")])
def test_an_invalid_timeout_setting_is_refused(tmp_path: Path, timeout: object) -> None:
    with pytest.raises(wrapper.WrapperError, match="timeout_seconds"):
        output(adapter_input(("e1", JANE), settings={"timeout_seconds": timeout}), tmp_path)

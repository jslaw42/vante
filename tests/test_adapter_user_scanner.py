"""The user-scanner adapter's wrapper: user-scanner's JSON results to contract records.

The wrapper runs inside the image, so these tests call it in-process: a fake stands in for
the user-scanner CLI, and recorded output is replayed from `tests/fixtures/user-scanner/`.
"""

import hashlib
import importlib
import io
import json
import subprocess
import tomllib
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import override

import pytest
from jsonschema import Draft202012Validator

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
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    SubjectOutcomeRecord,
    parse_record,
)
from vante.schema.entities import normalize_platform
from vante.store import AnalystInput, Store

# The adapter's name has a hyphen, so `from adapters... import` can't name it.
wrapper = importlib.import_module("adapters.user-scanner.wrapper")

FIXTURES = Path(__file__).parent / "fixtures" / "user-scanner"
RECORDED = FIXTURES / "example.json"
SMOKE = FIXTURES / "smoke.json"
SCHEMA = Path(__file__).parents[1] / "src" / "vante" / "schema" / "contract.schema.json"
ADAPTER = Path(__file__).parents[1] / "adapters" / "user-scanner"
MANIFEST = ADAPTER / "manifest.toml"
ALLOWLIST = ADAPTER / "allowlist.toml"
VERSION = "1.5.2.7"
IMAGE = PinnedImage(
    repository="ghcr.io/jslaw42/vante-adapter-user-scanner",
    tag=f"{VERSION}-0123456789ab",
    digest="sha256:" + "ab" * 32,
)
JANE = "jane.doe@example.com"
NOBODY = "no-such-user-7f3a9c@example.invalid"
ALLOWED = list(tomllib.loads(ALLOWLIST.read_text()))
SITE_NAMES = {
    "github": "Github",
    "gravatar": "Gravatar",
    "duolingo": "Duolingo",
    "dropbox": "Dropbox",
    "x": "X (twitter)",
    "spotify": "Spotify",
    "pinterest": "Pinterest",
    "instagram": "Instagram",
    "chess_com": "Chess.com",
    "tatacliq": "Tatacliq",
    "allen": "Allen",
}


def adapter_input(*inputs: tuple[str, str], settings: dict[str, object] | None = None) -> str:
    return json.dumps(
        {
            "contract_version": CONTRACT_VERSION,
            "inputs": [{"id": id_, "type": "email", "value": value} for id_, value in inputs],
            "settings": {} if settings is None else settings,
        }
    )


def result(
    module: str,
    email: str,
    status: str = "Not Registered",
    *,
    reason: str = "",
    extra: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """One entry of user-scanner's `-f json` output, as `Result.to_dict()` writes it."""
    return {
        "status": status,
        "reason": reason,
        "site_name": SITE_NAMES[module],
        "category": "Other",
        "url": "",
        "extra": dict(extra or {}),
        "media": {},
        "email": email,
    }


type Answer = Callable[[str, list[str]], list[dict[str, object]]]
"""What the fake tool reports for an email and the modules it was asked to run."""


def none_registered(email: str, modules: list[str]) -> list[dict[str, object]]:
    return [result(module, email) for module in modules]


class FakeScanner:
    """Stands in for the user-scanner CLI: records each call and writes canned `-o` JSON."""

    def __init__(
        self,
        answer: Answer = none_registered,
        *,
        returncode: int = 0,
        stderr: bytes = b"",
        timed_out: Callable[[str], bool] = lambda email: False,
    ) -> None:
        self.answer = answer
        self.returncode = returncode
        self.stderr = stderr
        self.timed_out = timed_out
        self.calls: list[tuple[list[str], dict[str, str], float]] = []
        self.files: dict[str, str] = {}

    @property
    def argvs(self) -> list[list[str]]:
        return [argv for argv, _, _ in self.calls]

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        argv = list(argv)
        self.calls.append((argv, dict(env), timeout))
        # Files the wrapper passes by path only exist during the call.
        if "-P" in argv:
            self.files["-P"] = Path(argv[argv.index("-P") + 1]).read_text()
        self.files["config"] = Path(env["USER_SCANNER_CONFIG"]).read_text()
        [email] = [arg.removeprefix("--email=") for arg in argv if arg.startswith("--email=")]
        if self.timed_out(email):
            raise subprocess.TimeoutExpired(argv, timeout, stderr=self.stderr)
        modules = argv[argv.index("-m") + 1].split(",")
        if self.returncode == 0:
            output = json.dumps(self.answer(email, modules))
            Path(argv[argv.index("-o") + 1]).write_text(output)
        return subprocess.CompletedProcess(argv, self.returncode, b"", self.stderr)


class Clock:
    """A fake monotonic clock that `sleep` and each tool call advance."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def output(
    stdin: str,
    tmp_path: Path,
    scanner: FakeScanner | None = None,
    clock: Clock | None = None,
    **env: str,
) -> str:
    """What the wrapper prints for `stdin`, with `ADAPTER_VERSION` and `env` set."""
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir(exist_ok=True)
    clock = clock or Clock()
    stdout = io.StringIO()
    wrapper.run(
        io.StringIO(stdin),
        stdout,
        env={"ADAPTER_VERSION": VERSION, **env},
        artifacts=artifacts,
        tmp=tmp_path,
        scanner=scanner or FakeScanner(),
        clock=clock,
        sleep=clock.sleep,
    )
    return stdout.getvalue()


def run_wrapper(
    stdin: str, tmp_path: Path, scanner: FakeScanner, clock: Clock | None = None, **env: str
) -> list[ContractRecord]:
    """Run the wrapper against a fake user-scanner and parse what it printed."""
    printed = output(stdin, tmp_path, scanner, clock, **env)
    return [parse_record(line) for line in printed.splitlines()]


def replay(stdin: str, tmp_path: Path) -> list[ContractRecord]:
    """Run the wrapper over the recorded user-scanner output and parse what it printed."""
    lines = output(stdin, tmp_path, ADAPTER_REPLAY=str(RECORDED)).splitlines()
    return [parse_record(line) for line in lines]


def recorded_input() -> str:
    return adapter_input(("e1", JANE), ("e2", NOBODY))


def accounts_on(records: list[ContractRecord]) -> list[tuple[str, str, dict[str, object]]]:
    """Each `has_account_on` as (input ID, platform, attributes), in output order."""
    platforms = {
        r.ref: r.value
        for r in records
        if isinstance(r, EntityRecord) and r.type is EntityType.PLATFORM
    }
    found = []
    for r in records:
        if isinstance(r, RelationRecord) and r.type is RelationType.HAS_ACCOUNT_ON:
            assert isinstance(r.source, IdEndpoint)
            assert isinstance(r.target, RefEndpoint)
            attributes: dict[str, object] = dict(r.attributes)
            found.append((str(r.source.id), platforms[r.target.ref], attributes))
    return found


def registered(records: list[ContractRecord]) -> list[tuple[str, str]]:
    """Each `registered` as (input ID, account), in output order."""
    accounts = {
        r.ref: r.value
        for r in records
        if isinstance(r, EntityRecord) and r.type is EntityType.ACCOUNT
    }
    pairs = []
    for r in records:
        if isinstance(r, RelationRecord) and r.type is RelationType.REGISTERED:
            assert isinstance(r.source, IdEndpoint)
            assert isinstance(r.target, RefEndpoint)
            pairs.append((str(r.source.id), accounts[r.target.ref]))
    return pairs


def outcomes(records: list[ContractRecord]) -> dict[str, str]:
    return {str(r.subject): r.status for r in records if isinstance(r, SubjectOutcomeRecord)}


# Replaying recorded output.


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
    clock = Clock()

    with pytest.raises(wrapper.WrapperError, match="/artifacts"):
        wrapper.run(
            io.StringIO(recorded_input()),
            io.StringIO(),
            env={"ADAPTER_VERSION": VERSION, "ADAPTER_REPLAY": str(RECORDED)},
            artifacts=not_a_dir,
            tmp=tmp_path,
            clock=clock,
            sleep=clock.sleep,
        )


# The manifest and the allowlist.


def test_the_manifest_takes_emails_to_platforms_and_accounts_passively_behind_a_proxy() -> None:
    manifest = read_manifest_file(MANIFEST)

    assert manifest.accepts == [EntityType.EMAIL]
    assert manifest.produces == [EntityType.PLATFORM, EntityType.ACCOUNT]
    assert (manifest.scope, manifest.batch, manifest.proxy) == (AdapterScope.PASSIVE, True, True)
    assert manifest.required_keys == []


def test_the_allowlist_names_each_module_with_a_platform_vante_takes() -> None:
    allowlist = wrapper.read_allowlist(ALLOWLIST)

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
        wrapper.read_allowlist(allowlist)


def test_site_names_follow_user_scanners_own_naming() -> None:
    assert {module: wrapper.site_name(module) for module in SITE_NAMES} == SITE_NAMES


# Running the tool.


def test_each_email_gets_one_email_scan_of_exactly_the_allowlisted_modules(
    tmp_path: Path,
) -> None:
    scanner = FakeScanner()

    run_wrapper(adapter_input(("e1", JANE), ("e2", NOBODY)), tmp_path, scanner)

    assert len(scanner.argvs) == 2
    for argv, email in zip(scanner.argvs, (JANE, NOBODY), strict=True):
        assert argv[0] == wrapper.USER_SCANNER
        assert argv[1:3] == [f"--email={email}", "-m"]
        assert argv[3].split(",") == ALLOWED
        assert argv[4:7] == ["-f", "json", "-o"]
        assert len(argv) == 8
    flags = {arg for argv in scanner.argvs for arg in argv}
    assert not flags & {"--hudson", "--hudson-scan", "--cross-scan", "--allow-loud", "-U"}


def test_the_tool_runs_without_update_checks_prompts_or_the_wrappers_environment(
    tmp_path: Path,
) -> None:
    scanner = FakeScanner()

    run_wrapper(
        adapter_input(("e1", JANE)),
        tmp_path,
        scanner,
        ADAPTER_PROXY="http://user:pass@10.0.0.2:3128",
    )

    [(_, env, _)] = scanner.calls
    assert json.loads(scanner.files["config"]) == {
        "auto_update_status": False,
        "auto_hudson_prompt": True,
        "auto_loud_single_module_prompt": True,
    }
    assert "ADAPTER_PROXY" not in env
    assert "ADAPTER_VERSION" not in env
    assert not any("pass" in value for value in env.values())


@pytest.mark.parametrize("scheme", ["http", "https", "socks5h"])
def test_the_proxy_reaches_the_tool_through_a_file_in_tmp_never_its_argv(
    tmp_path: Path, scheme: str
) -> None:
    scanner = FakeScanner()
    proxy = f"{scheme}://user:s3cret@10.0.0.2:3128"

    run_wrapper(adapter_input(("e1", JANE)), tmp_path, scanner, ADAPTER_PROXY=proxy)

    [argv] = scanner.argvs
    proxy_file = Path(argv[argv.index("-P") + 1])
    assert proxy_file.is_relative_to(tmp_path)
    assert scanner.files["-P"] == f"{proxy}\n"
    assert not any("s3cret" in arg for arg in argv)
    assert not proxy_file.exists(), "the proxy file is removed after the run"


@pytest.mark.parametrize(
    "proxy",
    [
        "ftp://user:s3cret@proxy.example:21",
        "socks5://user:s3cret@proxy.example:1080",
        "http://user:s3cret@proxy.example:3128/#\nhttp://evil",
        "http://user:s3cret@:3128",
        "# http://user:s3cret@proxy.example:3128",
    ],
)
def test_an_invalid_adapter_proxy_is_refused_without_leaking_credentials(
    tmp_path: Path, proxy: str
) -> None:
    scanner = FakeScanner()

    with pytest.raises(wrapper.WrapperError) as error:
        run_wrapper(adapter_input(("e1", JANE)), tmp_path, scanner, ADAPTER_PROXY=proxy)

    assert "s3cret" not in str(error.value)
    assert scanner.calls == []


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


# Per-subject failures and rate limits.


def test_a_failed_tool_run_fails_only_its_subject(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class FailsForNobody(FakeScanner):
        @override
        def __call__(
            self, argv: Sequence[str], env: Mapping[str, str], timeout: float
        ) -> subprocess.CompletedProcess[bytes]:
            self.returncode = 1 if f"--email={NOBODY}" in argv else 0
            self.stderr = b"Traceback: boom\n" if self.returncode else b""
            return super().__call__(argv, env, timeout)

    def jane_on_gravatar(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [
            result(m, email, "Registered" if m == "gravatar" else "Not Registered") for m in modules
        ]

    records = run_wrapper(
        adapter_input(("e1", JANE), ("e2", NOBODY)), tmp_path, FailsForNobody(jane_on_gravatar)
    )

    assert accounts_on(records) == [("e1", "gravatar", {})]
    assert outcomes(records) == {"e2": "failed"}
    err = capsys.readouterr().err
    assert "Traceback: boom" in err
    assert "exited with status 1" in err


def test_output_that_isnt_user_scanners_json_fails_its_subject(tmp_path: Path) -> None:
    def garbage(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [{"status": "Registered"}]

    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, FakeScanner(garbage))

    assert accounts_on(records) == []
    assert outcomes(records) == {"e1": "failed"}


def test_a_result_from_a_module_that_isnt_allowlisted_fails_its_subject(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def loud(email: str, modules: list[str]) -> list[dict[str, object]]:
        rogue = result("github", email, "Registered") | {"site_name": "Netflix"}
        return [rogue, *(result(m, email) for m in modules)]

    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, FakeScanner(loud))

    assert outcomes(records) == {"e1": "failed"}
    assert "'Netflix'" in capsys.readouterr().err


def test_a_subject_where_every_module_errs_failed(tmp_path: Path) -> None:
    def all_errors(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [result(m, email, "Error", reason="Connection timed out") for m in modules]

    clock = Clock()
    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, FakeScanner(all_errors), clock)

    assert outcomes(records) == {"e1": "failed"}
    assert clock.sleeps == [], "only rate limits and server errors are retried"


def test_some_modules_erring_doesnt_fail_the_subject(tmp_path: Path) -> None:
    def spotify_errs(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [
            result(m, email, "Error", reason="Unexpected error [400]")
            if m == "spotify"
            else result(m, email)
            for m in modules
        ]

    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, FakeScanner(spotify_errs))

    assert outcomes(records) == {}


def test_rate_limited_modules_are_retried_alone_with_backoff_and_count_once_answered(
    tmp_path: Path,
) -> None:
    calls = 0

    def limited_twice(email: str, modules: list[str]) -> list[dict[str, object]]:
        nonlocal calls
        calls += 1
        if calls < 3:
            return [
                result(m, email, "Error", reason="Rate limited (429)")
                if m in {"x", "instagram"}
                else result(m, email)
                for m in modules
            ]
        return [result(m, email, "Registered") for m in modules]

    clock = Clock()
    scanner = FakeScanner(limited_twice)
    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, scanner, clock)

    assert [argv[3] for argv in scanner.argvs] == [",".join(ALLOWED), "x,instagram", "x,instagram"]
    assert clock.sleeps == list(wrapper.RETRY_DELAYS)
    assert accounts_on(records) == [("e1", "twitter", {}), ("e1", "instagram", {})]
    assert outcomes(records) == {}


def test_a_rate_limit_that_persists_marks_the_subject_rate_limited(tmp_path: Path) -> None:
    def x_limited(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [
            result(m, email, "Error", reason="Rate limited wait for few minutes or use '-d' flag")
            if m == "x"
            else result(m, email, "Registered" if m == "dropbox" else "Not Registered")
            for m in modules
        ]

    clock = Clock()
    scanner = FakeScanner(x_limited)
    records = run_wrapper(adapter_input(("e1", JANE), ("e2", NOBODY)), tmp_path, scanner, clock)

    assert len(scanner.argvs) == 2 * (1 + len(wrapper.RETRY_DELAYS))
    assert accounts_on(records) == [("e1", "dropbox", {}), ("e2", "dropbox", {})]
    assert outcomes(records) == {"e1": "rate_limited", "e2": "rate_limited"}


def test_a_server_error_is_retried_and_one_that_persists_counts_as_an_error(
    tmp_path: Path,
) -> None:
    def server_errors(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [result(m, email, "Error", reason="HTTP 503") for m in modules]

    clock = Clock()
    scanner = FakeScanner(server_errors)
    records = run_wrapper(adapter_input(("e1", JANE)), tmp_path, scanner, clock)

    assert len(scanner.argvs) == 1 + len(wrapper.RETRY_DELAYS)
    assert outcomes(records) == {"e1": "failed"}


def test_retries_stop_when_the_time_budget_cant_cover_another_call(tmp_path: Path) -> None:
    def limited(email: str, modules: list[str]) -> list[dict[str, object]]:
        return [result(m, email, "Error", reason="Status 429") for m in modules]

    clock = Clock()
    scanner = FakeScanner(limited)
    settings: dict[str, object] = {"timeout_seconds": wrapper.RETRY_DELAYS[0] + 1}
    records = run_wrapper(adapter_input(("e1", JANE), settings=settings), tmp_path, scanner, clock)

    assert len(scanner.argvs) == 1
    assert outcomes(records) == {"e1": "rate_limited"}


def test_a_timed_out_call_fails_its_subject_and_later_subjects_get_the_rest_of_the_budget(
    tmp_path: Path,
) -> None:
    scanner = FakeScanner(timed_out=lambda email: email == JANE)
    clock = Clock()

    records = run_wrapper(
        adapter_input(("e1", JANE), ("e2", NOBODY), settings={"timeout_seconds": 300}),
        tmp_path,
        scanner,
        clock,
    )

    assert [timeout for _, _, timeout in scanner.calls] == [300, 300]
    assert outcomes(records) == {"e1": "failed"}


def test_subjects_left_when_the_budget_is_spent_fail_without_a_call(tmp_path: Path) -> None:
    clock = Clock()

    class Slow(FakeScanner):
        @override
        def __call__(
            self, argv: Sequence[str], env: Mapping[str, str], timeout: float
        ) -> subprocess.CompletedProcess[bytes]:
            clock.now += 100
            return super().__call__(argv, env, timeout)

    scanner = Slow()
    records = run_wrapper(
        adapter_input(("e1", JANE), ("e2", NOBODY), settings={"timeout_seconds": 100}),
        tmp_path,
        scanner,
        clock,
    )

    assert len(scanner.argvs) == 1
    assert outcomes(records) == {"e2": "failed"}


# Input.


@pytest.mark.parametrize(
    "email",
    [
        "j[a-z]{3}@example.com",  # user-scanner would expand it into other addresses
        "j\\a@example.com",
        "jane@xn--80ak6aa92e.xn--p1ai",  # user-scanner wants an alphabetic TLD
        "jane doe@example.com",
    ],
)
def test_an_email_user_scanner_would_misread_fails_its_subject_without_a_call(
    tmp_path: Path, email: str
) -> None:
    scanner = FakeScanner()

    records = run_wrapper(adapter_input(("e1", email), ("e2", JANE)), tmp_path, scanner)

    assert [argv[1] for argv in scanner.argvs] == [f"--email={JANE}"]
    assert outcomes(records) == {"e1": "failed"}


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

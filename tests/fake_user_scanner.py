"""A fake user-scanner, the results it writes, and what the user-scanner wrapper makes of them."""

import importlib
import json
import subprocess
import tomllib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from wrapper_support import Clock, printed

from vante.schema import (
    CONTRACT_VERSION,
    ContractRecord,
    EntityRecord,
    EntityType,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    parse_record,
)

# The adapter's name has a hyphen, so `from adapters... import` can't name it.
wrapper = importlib.import_module("adapters.user-scanner.wrapper")
ADAPTER = Path(__file__).parents[1] / "adapters" / "user-scanner"
ALLOWLIST = ADAPTER / "allowlist.toml"
VERSION = "1.5.2.7"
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


def output(
    stdin: str,
    tmp_path: Path,
    scanner: FakeScanner | None = None,
    clock: Clock | None = None,
    **env: str,
) -> str:
    """What the wrapper prints for `stdin`, with `ADAPTER_VERSION` and `env` set."""
    return printed(
        lambda container: wrapper.run(
            container, scanner=scanner or FakeScanner(), clock=clock or Clock()
        ),
        stdin,
        {"ADAPTER_VERSION": VERSION, **env},
        tmp_path,
    )


def run_wrapper(
    stdin: str, tmp_path: Path, scanner: FakeScanner, clock: Clock | None = None, **env: str
) -> list[ContractRecord]:
    """Run the wrapper against a fake user-scanner and parse what it printed."""
    printed = output(stdin, tmp_path, scanner, clock, **env)
    return [parse_record(line) for line in printed.splitlines()]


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

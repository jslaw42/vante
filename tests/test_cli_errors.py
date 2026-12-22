"""How the CLI ends a command that fails: a message for the analyst, or a traceback for a bug."""

import errno
import importlib
import pkgutil
from pathlib import Path

import pytest
from cli_support import replace_dependencies, runner
from typer.testing import Result

import vante
from vante.adapters.base import AdapterRunError, RunnerError
from vante.adapters.http import RateLimitedError, SourceError
from vante.adapters.images import ImagesLockError
from vante.adapters.manifest import ManifestError
from vante.adapters.registry import UnknownAdapterError
from vante.agent_tools import AgentToolError
from vante.agents.dispatcher import LeadDispatchError
from vante.agents.lead import LeadAgentError
from vante.approvals import ApprovalError, ProviderNotApproved
from vante.claims import ClaimRefusal, ClaimRefusedError
from vante.cli import app
from vante.config import ConfigError
from vante.container_runner import PullError
from vante.egress import EgressError
from vante.errors import VanteError
from vante.ingest import IngestError
from vante.leads import RunRefusedError
from vante.llm import LlmError
from vante.llm_transport import TransportError
from vante.project import ProjectError
from vante.redaction import RedactedError
from vante.schema import IdKind, InvalidIdentifierError, InvalidVanteIdError, VanteId
from vante.setup import SetupError
from vante.specialists import SpecialistError, UnknownSpecialistError
from vante.store import StoreError
from vante.tools import UnknownToolError

SECRET = "sk-very-secret-value"  # noqa: S105 - a made-up key

ANALYST_ERRORS = (
    AdapterRunError,
    ApprovalError,
    ConfigError,
    EgressError,
    ImagesLockError,
    LeadAgentError,
    LeadDispatchError,
    LlmError,
    ManifestError,
    ProjectError,
    ProviderNotApproved,
    PullError,
    RunRefusedError,
    RunnerError,
    SetupError,
    SpecialistError,
    StoreError,
    TransportError,
    UnknownAdapterError,
    UnknownSpecialistError,
    UnknownToolError,
)
NOT_FOR_THE_ANALYST = {
    AgentToolError,  # written for an agent
    InvalidIdentifierError,  # a validation error, reported by the code that asked
    InvalidVanteIdError,  # likewise
    RateLimitedError,  # as SourceError
    RedactedError,  # stands in for an unexpected error
    SourceError,  # becomes a subject's outcome inside the adapter
}


@pytest.fixture(autouse=True)
def environment(clean_environment: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VANTE_KEYS__COMPANIES_HOUSE", SECRET)
    monkeypatch.chdir(tmp_path)


def fail_with(error: Exception, monkeypatch: pytest.MonkeyPatch) -> Result:
    """Run a command whose registry can't be read because of `error`."""

    def broken_registry() -> None:
        raise error

    replace_dependencies(monkeypatch, registry=broken_registry)
    return runner.invoke(app, ["tools", "list"])


@pytest.mark.parametrize(
    "error",
    [
        *(kind("it broke") for kind in ANALYST_ERRORS),
        ClaimRefusedError(ClaimRefusal(claim=VanteId(IdKind.CLAIM, 1), reason="it broke")),
        IngestError(3, "it broke"),
        PermissionError(errno.EACCES, "it broke", "file"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_an_error_for_the_analyst_is_one_message_and_exit_status_1(
    error: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = fail_with(error, monkeypatch)

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.stderr == f"error: {error}\n"
    assert result.stdout == ""


@pytest.mark.parametrize(
    "error", [RuntimeError("a bug"), ValueError("a bug"), LookupError("a bug")], ids=repr
)
def test_an_unexpected_error_surfaces_as_a_bug(
    error: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = fail_with(error, monkeypatch)

    assert result.exit_code == 1
    assert result.exception is error
    assert "error:" not in result.output


def test_both_kinds_of_error_are_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    reported = fail_with(StoreError(f"it broke on {SECRET}"), monkeypatch)
    unexpected = fail_with(RuntimeError(f"a bug with {SECRET}"), monkeypatch)

    redacted = "[REDACTED:keys.companies_house]"
    assert reported.stderr == f"error: it broke on {redacted}\n"
    assert isinstance(unexpected.exception, RuntimeError)
    assert str(unexpected.exception) == f"a bug with {redacted}"


def test_a_closed_output_ends_the_command_without_a_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = fail_with(BrokenPipeError(errno.EPIPE, "Broken pipe"), monkeypatch)

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.output == ""


def test_an_argument_that_is_not_utf_8_is_reported_without_a_traceback() -> None:
    assert runner.invoke(app, ["init"]).exit_code == 0

    result = runner.invoke(app, ["ls", "--inv", "\udcff"])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.stderr.startswith("error: 'utf-8' codec can't encode")


def test_every_error_vante_defines_is_listed_here() -> None:
    for module in pkgutil.walk_packages(vante.__path__, "vante."):
        if not module.name.endswith("__main__"):
            importlib.import_module(module.name)

    def subclasses(kind: type[BaseException]) -> set[type[BaseException]]:
        found = set(kind.__subclasses__())
        return found.union(*(subclasses(child) for child in found))

    assert set(VanteError.__subclasses__()) == {*ANALYST_ERRORS, ClaimRefusedError, IngestError}
    ours = {kind for kind in subclasses(Exception) if kind.__module__.startswith("vante.")}

    assert {kind for kind in ours if not issubclass(kind, VanteError)} == NOT_FOR_THE_ANALYST

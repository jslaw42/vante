"""Container adapter runs through `run_adapter`: the argv a run should give, and what it stored."""

import asyncio
import os
import re
from pathlib import Path
from typing import override

import pytest
from adapter_runs import run_adapter
from fake_containers import FakeContainerCli, FakeRun
from fake_registry import E1
from fake_registry import FORWARDER_IMAGE as FORWARDER
from fake_registry import SUBFINDER_IMAGE as IMAGE
from fake_registry import fixture_registry as registry

from vante.adapters.base import (
    AdapterRunError,
)
from vante.schema import (
    VanteId,
)
from vante.store import AdapterRun, Snapshot, Store


async def snapshot(project: Path) -> Snapshot:
    async with await Store.open(project) as store:
        return await store.snapshot()


async def evidence_of(project: Path, evidence: VanteId) -> AdapterRun:
    async with await Store.open(project) as store:
        record = (await store.get_evidence(evidence)).record
    assert isinstance(record, AdapterRun)
    return record


def write_config(tmp_path: Path, text: str) -> None:
    config = tmp_path / "xdg" / "vante" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(text, encoding="utf-8")


def only_run(containers: FakeContainerCli) -> tuple[FakeRun, str]:
    """The one run vante started, and its token."""
    [run] = containers.runs
    return run, run.args[run.args.index("--name") + 1].removeprefix("vante-")


def no_run_directories(project: Path) -> bool:
    runs = project / "artifacts" / ".runs"
    return not runs.exists() or not any(runs.iterdir())


async def failed(
    project: Path, containers: FakeContainerCli, error: type[Exception] = AdapterRunError
) -> str:
    """Run what must fail; check nothing was stored, no run directory is left, and return
    the message."""
    before = await snapshot(project)
    with pytest.raises(error) as caught:
        async with asyncio.timeout(5):  # a run that never ends would hang the tests
            await run_adapter(
                project, "subfinder", E1, "acme", registry=registry(), containers=containers
            )
    assert await snapshot(project) == before
    assert no_run_directories(project)
    return str(caught.value)


class _Lease(str):
    """Matches the `vante.expires=<unix time>` label of a run, whatever its time. A `str`, so
    Python asks it first when it is compared with one."""

    __slots__ = ()

    @override
    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and re.fullmatch(r"vante\.expires=[0-9]+", other) is not None

    @override
    def __hash__(self) -> int:
        return 0


LEASE = _Lease("vante.expires=<unix time>")


def hardened_run(token: str, user: str = f"{os.getuid()}:{os.getgid()}") -> list[str]:
    """ADR-0020's `docker run` flags up to `--user`, for the container `vante-<token>`."""
    return [
        "run",
        "--rm",
        "-i",
        "--pull",
        "never",
        "--name",
        f"vante-{token}",
        "--label",
        f"vante.run={token}",
        "--label",
        LEASE,
        "--read-only",
        "--tmpfs",
        # The container's /tmp, sized at the manifest's 64m, in bytes.
        "/tmp:rw,nosuid,nodev,size=67108864",  # noqa: S108
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        user,
    ]


CLEARED_PROXY_ARGS = [
    "-e",
    "HTTP_PROXY=",
    "-e",
    "HTTPS_PROXY=",
    "-e",
    "ALL_PROXY=",
    "-e",
    "NO_PROXY=",
    "-e",
    "http_proxy=",
    "-e",
    "https_proxy=",
    "-e",
    "all_proxy=",
    "-e",
    "no_proxy=",
]


TOR = '[egress]\nprofile = "tor"\n[egress.profiles.tor]\nurl = "socks5h://127.0.0.1:9050"\n'


def forwarder_run(token: str, *extra: str) -> tuple[str, ...]:
    """The forwarder's hardened `docker run -d` on the egress network."""
    return (
        "run",
        "-d",
        "--rm",
        "--pull",
        "never",
        "--name",
        f"vante-forwarder-{token}",
        "--label",
        f"vante.run={token}",
        "--label",
        LEASE,
        "--read-only",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=16777216",  # noqa: S108
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--pids-limit",
        "64",
        "--memory",
        "67108864",
        "--cpus",
        "0.5",
        "--network",
        f"vante-egress-{token}",
        *extra,
        "-e",
        "UPSTREAM_HOST",
        "-e",
        "UPSTREAM_PORT",
        FORWARDER,
    )


STALE_CLEANUP = [
    (
        "ps",
        "-a",
        "--filter",
        "label=vante.run",
        "--format",
        '{{.Names}}\t{{.Label "vante.expires"}}',
    ),
    (
        "network",
        "ls",
        "--filter",
        "label=vante.run",
        "--format",
        '{{.Name}}\t{{.Label "vante.expires"}}',
    ),
]


def proxied_setup(token: str, *forwarder_extra: str) -> list[tuple[str, ...]]:
    """What a proxied run does before the tool starts, after the image checks."""
    return [
        *STALE_CLEANUP,
        (
            "network",
            "create",
            "--internal",
            "-o",
            "com.docker.network.bridge.gateway_mode_ipv4=isolated",
            "-o",
            "com.docker.network.bridge.gateway_mode_ipv6=isolated",
            "--label",
            f"vante.run={token}",
            "--label",
            LEASE,
            f"vante-egress-{token}",
        ),
        ("network", "inspect", "--format", "{{json .IPAM.Config}}", f"vante-egress-{token}"),
        forwarder_run(token, *forwarder_extra),
        ("network", "connect", "bridge", f"vante-forwarder-{token}"),
        (
            "inspect",
            "--format",
            f'{{{{(index .NetworkSettings.Networks "vante-egress-{token}").IPAddress}}}}',
            f"vante-forwarder-{token}",
        ),
        (
            "exec",
            f"vante-forwarder-{token}",
            "python3",
            "-I",
            "-B",
            "/opt/vante/forwarder.py",
            "--probe",
        ),
    ]


def teardown(token: str) -> list[tuple[str, ...]]:
    """What every proxied run does last, however it ends."""
    return [
        ("rm", "-f", f"vante-forwarder-{token}", f"vante-{token}"),
        ("network", "rm", f"vante-egress-{token}"),
    ]


def image_checks() -> list[tuple[str, ...]]:
    return [
        ("image", "inspect", "--format", "{{.Id}}", IMAGE),
        ("image", "inspect", "--format", "{{.Id}}", FORWARDER),
    ]

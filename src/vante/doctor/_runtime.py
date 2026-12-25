"""The container runtime: whether vante can run containers through it, and why not."""

from dataclasses import dataclass

from vante.adapters.base import RunnerError
from vante.container_runner import ContainerCli, ask_daemon
from vante.doctor._checks import Check, Status
from vante.redaction import redact_url

_LOCAL_ENDPOINTS = ("unix://", "npipe://")
"""Docker endpoints on this machine; anything else (`tcp://`, `ssh://`) is a remote daemon."""


@dataclass(frozen=True, kw_only=True)
class Runtime:
    """What `check_runtime` found out about the container CLI."""

    binary: str
    podman: bool = False
    checks: tuple[Check, ...]
    error: str | None = None
    """Why container adapters can't run through this runtime; `None` when usable."""

    @property
    def usable(self) -> bool:
        """Whether vante can run containers through it: no check failed."""
        return all(check.status is not Status.FAILED for check in self.checks)


async def check_runtime(cli: ContainerCli, binary: str) -> Runtime:
    """The container CLI `binary`: on PATH, its daemon answering, and a setup vante supports.

    `vante doctor` and `vante setup` both show these checks, so the advice is the same.
    """

    def failed(detail: str, *, error: str | None = None) -> Runtime:
        return Runtime(
            binary=binary,
            checks=(Check(name=binary, status=Status.FAILED, detail=detail),),
            error=detail if error is None else error,
        )

    context = None
    if binary != "podman":
        # The context first: a remote daemon is never contacted, not even by `info`.
        try:
            context = await _context(cli)
        except RunnerError as error:
            return failed(str(error))
        if context.status is Status.FAILED:
            skipped = Check(
                name=binary,
                status=Status.SKIPPED,
                detail="found; its daemon wasn't asked, since vante doesn't use a remote one",
            )
            return Runtime(binary=binary, checks=(skipped, context), error=context.detail)
    try:
        answer = await ask_daemon(cli, binary)
    except RunnerError as error:
        return failed(str(error))
    if answer.down is not None:
        return failed(
            f"found, but its daemon doesn't answer: {answer.down}",
            error=f"{binary}'s daemon doesn't answer: {answer.down}",
        )
    daemon = answer.info
    if answer.podman:
        version = daemon.get("version")
        number = version.get("Version") if isinstance(version, dict) else None
        detail = (
            f"Podman {number or '(unknown version)'}, whose daemon answers; vante supports it "
            "for direct runs, but not yet for proxied container runs"
        )
        return Runtime(
            binary=binary,
            podman=True,
            checks=(Check(name=binary, status=Status.WARNING, detail=detail),),
        )
    system = daemon.get("OperatingSystem") or "unknown system"
    version = daemon.get("ServerVersion") or "unknown"
    checks = [
        Check(
            name=binary,
            status=Status.OK,
            detail=f"found; the daemon answers ({system}, version {version})",
        ),
        context if context is not None else await _context(cli),
    ]
    rootless = any("name=rootless" in str(option) for option in daemon.get("SecurityOptions") or [])
    checks.append(
        Check(
            name="rootless",
            status=Status.FAILED,
            detail="yes: vante doesn't support rootless Docker yet",
        )
        if rootless
        else Check(name="rootless", status=Status.OK, detail="no")
    )
    return Runtime(
        binary=binary,
        checks=tuple(checks),
        error="vante doesn't support rootless Docker yet" if rootless else None,
    )


async def _context(cli: ContainerCli) -> Check:
    """Whether the current Docker context (`DOCKER_HOST` included) is a local socket."""
    inspected = await cli.call(["context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
    host = inspected.stdout.strip()
    if inspected.exit_status != 0 or not host:
        error = inspected.reason
        return Check(
            name="context",
            status=Status.WARNING,
            detail=f"vante couldn't tell whether it is local: {error}",
        )
    if host.startswith(_LOCAL_ENDPOINTS):
        return Check(name="context", status=Status.OK, detail=f"local ({host})")
    return Check(
        name="context",
        status=Status.FAILED,
        detail=f"remote ({redact_url(host)}): vante doesn't support remote Docker contexts yet",
    )

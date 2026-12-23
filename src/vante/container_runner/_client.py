"""The container client: the `ContainerCli` interface, and `DockerCli`, which runs the binary.

vante talks to the container runtime only through the `container.cli` binary (ADR-0013), and
only through this interface. Tests use a fake that replays a canned run, so pytest never runs
Docker. Argv never goes through a shell.
"""

import asyncio
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from vante.adapters.base import RunnerError
from vante.container_runner._output import STDERR_TAIL_LINES, indented
from vante.container_runner._process import Subprocess, stopped_on_error
from vante.errors import VanteError


class ContainerProcess(Protocol):
    """A running `docker run`: its output streams and its exit status."""

    @property
    def stdout(self) -> asyncio.StreamReader: ...

    @property
    def stderr(self) -> asyncio.StreamReader: ...

    async def wait(self) -> int:
        """Wait for the container CLI to exit and return its exit status."""
        ...

    def kill_local(self) -> None:
        """Kill the container CLI itself, when killing the container didn't end it."""
        ...

    async def close(self) -> None:
        """Release what the process still holds, after it was killed."""
        ...


class PullError(VanteError):
    """The container CLI couldn't pull an image."""


@dataclass(frozen=True, kw_only=True)
class Completed:
    """A container CLI command that ran to its end: its exit status and output."""

    exit_status: int
    stdout: str
    stderr: str

    @property
    def reason(self) -> str:
        """What the command said last: its last line on stderr, or its exit status if stderr is
        empty. Used to say why a command failed or gave no useful answer."""
        lines = self.stderr.strip().splitlines()
        return lines[-1].strip() if lines else f"exit status {self.exit_status}"


class ContainerCli(Protocol):
    """The container CLI, as vante uses it: run, kill, image inspection and pulls, and
    `call` for every other command (networks, the egress forwarder, cleanup).

    Only `vante tools pull` pulls; the container runner never does (ADR-0020).
    """

    async def run(
        self, args: Sequence[str], *, stdin: bytes, env: Mapping[str, str] | None = None
    ) -> ContainerProcess:
        """Start the CLI with `args` (`run …`), and write `stdin` to it, then close it.

        `env` is added to the CLI's environment, for `-e NAME` to pass by name.
        """
        ...

    async def call(self, args: Sequence[str], *, env: Mapping[str, str] | None = None) -> Completed:
        """Run the CLI with `args` to its end, with `env` added to its environment."""
        ...

    async def kill(self, name: str) -> None:
        """Kill the container called `name`. A container that is already gone is no error."""
        ...

    async def has_image(self, reference: str) -> bool:
        """Whether the image `reference` is present locally, without pulling it."""
        ...

    async def image_size(self, reference: str) -> int | None:
        """The size in bytes of the local image `reference`, or `None` if it isn't present."""
        ...

    async def pull(
        self,
        reference: str,
        *,
        platform: str | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        """Pull the image `reference` from its registry, for `platform` if one is given, and
        report each line of the CLI's progress to `progress`. `PullError` if it fails."""
        ...


class DockerCli:
    """The real container CLI: `container.cli` (`docker` by default) run as a subprocess."""

    def __init__(self, binary: str) -> None:
        self._binary = binary

    async def run(
        self, args: Sequence[str], *, stdin: bytes, env: Mapping[str, str] | None = None
    ) -> ContainerProcess:
        process = await self._start(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        return Subprocess(process, stdin)

    async def call(self, args: Sequence[str], *, env: Mapping[str, str] | None = None) -> Completed:
        process = await self._start(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        async with stopped_on_error(process):
            stdout, stderr = await process.communicate()
        return Completed(
            exit_status=await process.wait(),
            stdout=stdout.decode(errors="replace"),
            stderr=stderr.decode(errors="replace"),
        )

    async def kill(self, name: str) -> None:
        process = await self._start(
            "kill", name, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        async with stopped_on_error(process):
            await process.wait()

    async def has_image(self, reference: str) -> bool:
        process = await self._start(
            "image",
            "inspect",
            "--format",
            "{{.Id}}",
            reference,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        async with stopped_on_error(process):
            exit_status = await process.wait()
        return exit_status == 0

    async def image_size(self, reference: str) -> int | None:
        inspected = await self.call(["image", "inspect", "--format", "{{.Size}}", reference])
        if inspected.exit_status != 0:
            return None
        try:
            return int(inspected.stdout.strip())
        except ValueError:
            return None

    async def pull(
        self,
        reference: str,
        *,
        platform: str | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        process = await self._start(
            "pull",
            *(["--platform", platform] if platform is not None else []),
            reference,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        if process.stdout is None or process.stderr is None:
            raise ValueError("the container CLI must be started with stdout and stderr piped")

        async def report(stdout: asyncio.StreamReader) -> None:
            while line := await stdout.readline():
                if progress is not None and (text := line.decode(errors="replace").rstrip()):
                    progress(text)

        async with stopped_on_error(process):
            _, stderr = await asyncio.gather(report(process.stdout), process.stderr.read())
            exit_status = await process.wait()
        if exit_status != 0:
            tail = stderr.decode(errors="replace").splitlines()[-STDERR_TAIL_LINES:]
            message = f"pulling {reference} failed with status {exit_status}"
            if tail:
                message += f":\n{indented(tail)}"
            raise PullError(message)

    async def _start(
        self, *args: str, env: Mapping[str, str] | None = None, **streams: int
    ) -> asyncio.subprocess.Process:
        environment = None if env is None else {**os.environ, **env}
        try:
            return await asyncio.create_subprocess_exec(
                self._binary,
                *args,
                env=environment,
                # Own session so terminal SIGINT reaches only vante, and vante decides what to kill.
                start_new_session=True,
                **streams,  # ty: ignore[invalid-argument-type]
            )
        except FileNotFoundError:
            raise RunnerError(
                f"the container CLI {self._binary!r} isn't installed or isn't on PATH; "
                "install Docker, OrbStack, Colima or Podman, or set container.cli"
            ) from None

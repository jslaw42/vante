"""The container CLI's subprocesses: stopping one for good, and the one behind a run."""

import asyncio
import contextlib
import os
import signal
from collections.abc import AsyncGenerator

KILL_DEADLINE = 10.0
"""Seconds killing a container, or a subprocess of the container CLI, may take."""


def _kill_process_group(process: asyncio.subprocess.Process) -> None:
    """Kill `process` and its process group, unless `process` has already been reaped."""
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            process.kill()


def _close_pipes(process: asyncio.subprocess.Process) -> None:
    """Close `process`'s pipe transports so `wait()` doesn't wait on inherited pipe fds
    (on Python 3.12, `BaseSubprocessTransport` only finishes `wait()` once every pipe is
    disconnected). `asyncio.subprocess.Process` exposes no public way to close its pipes."""
    transport = getattr(process, "_transport", None)
    if transport is None:
        return
    for fd in (0, 1, 2):
        pipe = transport.get_pipe_transport(fd)
        if pipe is not None:
            pipe.close()


def _close_transport(process: asyncio.subprocess.Process) -> None:
    """Close `process`'s transport and pipes so nothing leaks or emits a `ResourceWarning`.
    `asyncio.subprocess.Process` exposes no public close method."""
    transport = getattr(process, "_transport", None)
    if transport is not None:
        with contextlib.suppress(PermissionError):
            transport.close()


async def _stop(process: asyncio.subprocess.Process) -> None:
    """Kill `process`'s whole process group, close its pipes, and reap `process`."""
    _kill_process_group(process)
    _close_pipes(process)
    try:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(KILL_DEADLINE):
                await process.wait()
    finally:
        _close_transport(process)
    await asyncio.sleep(0)


@contextlib.asynccontextmanager
async def stopped_on_error(process: asyncio.subprocess.Process) -> AsyncGenerator[None]:
    """Stop `process` for good if the block fails, is cancelled or is interrupted."""
    try:
        yield
    except BaseException:
        await _stop(process)
        raise


class Subprocess:
    """A `docker run` subprocess, with stdin written in the background."""

    def __init__(self, process: asyncio.subprocess.Process, stdin: bytes) -> None:
        if process.stdin is None or process.stdout is None or process.stderr is None:
            raise ValueError("the container CLI must be started with all three streams piped")
        self._process = process
        self.stdout = process.stdout
        self.stderr = process.stderr
        self._stdin = asyncio.create_task(self._write(process.stdin, stdin))

    @staticmethod
    async def _write(writer: asyncio.StreamWriter, data: bytes) -> None:
        # A container that exits without reading all of its input isn't an error here;
        # its exit status says how the run went.
        try:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                await writer.wait_closed()

    def kill_local(self) -> None:
        """Kill the local CLI process group if `docker kill` didn't stop it before the deadline."""
        _kill_process_group(self._process)

    async def close(self) -> None:
        """Stop writing stdin and close the subprocess transport and its pipes."""
        try:
            if not self._stdin.done():
                self._stdin.cancel()
                stdin = self._process.stdin
                if stdin is not None and stdin.transport.get_write_buffer_size() > 0:
                    stdin.transport.abort()
                try:
                    await self._stdin
                except asyncio.CancelledError:
                    if not self._stdin.cancelled():
                        raise
        finally:
            _close_transport(self._process)
        await asyncio.sleep(0)

    async def wait(self) -> int:
        status = await self._process.wait()
        try:
            await asyncio.shield(self._stdin)
        except asyncio.CancelledError:
            if not self._stdin.cancelled():
                raise
        return status

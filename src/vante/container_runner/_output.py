"""What containers and the container CLI write: a run's contract records and stderr, and the end
of a failed command's stderr."""

import asyncio

from pydantic import ValidationError

from vante.adapters.base import AdapterRunError
from vante.schema import ContractRecord, parse_record

STDOUT_CAP = 64 * 2**20
"""How much a container adapter may write to stdout: 64 MiB."""

STDERR_CAP = 64 * 2**20
"""How much of a container adapter's stderr is kept as an artifact; the rest is dropped."""

STDERR_TAIL_LINES = 20
"""How many of stderr's last lines a failed run's error shows."""

_CHUNK = 2**16
_STDERR_TAIL_BYTES = 2**16


def indented(lines: list[str]) -> str:
    """`lines` of a command's stderr as an error message shows them."""
    return "\n".join(f"  {line}" for line in lines)


def last_lines(stderr: str) -> str:
    """The end of a failed command's `stderr`, to append to an error message; empty if there is
    none."""
    lines = stderr.splitlines()[-STDERR_TAIL_LINES:]
    return f":\n{indented(lines)}" if lines else ""


async def drain(stream: asyncio.StreamReader) -> None:
    while await stream.read(_CHUNK):
        pass


async def read_records(
    stdout: asyncio.StreamReader, adapter: str, records: list[ContractRecord]
) -> bytes:
    """Parse the contract records on stdout into `records` line by line as they arrive,
    within the cap. Returns the last line if it doesn't end in a newline: a run that crashed
    may have cut it off, so it is only parsed once the exit status says the run succeeded."""
    pending = bytearray()
    total = 0
    while chunk := await stdout.read(_CHUNK):
        total += len(chunk)
        if total > STDOUT_CAP:
            raise AdapterRunError(
                f"the {adapter} adapter wrote more than {STDOUT_CAP // 2**20} MiB to stdout"
            )
        start = len(pending)
        pending += chunk
        end = pending.find(b"\n", start)
        line_start = 0
        while end != -1:
            records.append(parse_line(bytes(pending[line_start:end]), len(records) + 1, adapter))
            line_start = end + 1
            end = pending.find(b"\n", line_start)
        del pending[:line_start]
    return bytes(pending)


def parse_line(line: bytes, number: int, adapter: str) -> ContractRecord:
    def malformed(detail: str) -> AdapterRunError:
        return AdapterRunError(
            f"line {number} of the {adapter} adapter's output isn't a contract record: {detail}"
        )

    try:
        return parse_record(line.decode())
    except UnicodeDecodeError:
        raise malformed("it isn't UTF-8") from None
    except ValidationError as error:
        problem = error.errors()[0]
        location = ".".join(str(part) for part in problem["loc"])
        raise malformed(f"{location}: {problem['msg']}" if location else problem["msg"]) from None


class Stderr:
    """Stderr as it arrives: kept whole for the artifact, and its tail for an error."""

    def __init__(self) -> None:
        self._head = bytearray()
        self._tail = bytearray()

    async def read(self, stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(_CHUNK):
            if len(self._head) < STDERR_CAP:
                self._head += chunk[: STDERR_CAP - len(self._head)]
            self._tail += chunk
            del self._tail[:-_STDERR_TAIL_BYTES]

    def head(self) -> bytes:
        return bytes(self._head)

    def tail(self) -> list[str]:
        text = self._tail.decode(errors="replace")
        return text.splitlines()[-STDERR_TAIL_LINES:]

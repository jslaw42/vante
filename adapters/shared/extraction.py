"""A page's main text and title, taken by the trafilatura command in the image."""

import json
import os
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass

TRAFILATURA = "/opt/venv/bin/trafilatura"
EXTRACT_TIMEOUT_SECONDS = 60.0

type Trafilatura = Callable[[Sequence[str], bytes, float], subprocess.CompletedProcess[bytes]]
"""Runs trafilatura with an argv, the page on stdin and a timeout, returning its output."""


@dataclass(frozen=True)
class ExtractedText:
    """What trafilatura takes from a page: its main text and, if it finds one, its title."""

    text: str
    title: str | None
    raw: bytes


class ExtractionError(Exception):
    """trafilatura failed on a page."""


def extract_text(page: bytes, *, timeout: float, trafilatura: Trafilatura) -> ExtractedText | None:
    """The main text and title of an HTML page, or `None` when trafilatura finds no text.

    trafilatura runs as its own command with the page on stdin, so it reads no file and fetches
    nothing, and detects the page's character set itself. `trafilatura` runs it, given the
    argv, the page and `timeout`. Raises `ExtractionError` when it fails or times out.
    """
    argv = [TRAFILATURA, "--output-format", "json", "--with-metadata"]
    try:
        result = trafilatura(argv, page, timeout)
    except subprocess.TimeoutExpired:
        raise ExtractionError(f"trafilatura took longer than {timeout:g}s") from None
    except OSError as error:
        raise ExtractionError(f"trafilatura didn't run: {error}") from None
    if result.returncode != 0:
        raise ExtractionError(f"trafilatura exited with status {result.returncode}")
    output = result.stdout.strip()
    if not output:
        return None
    try:
        data = json.loads(output)
    except ValueError:
        raise ExtractionError("trafilatura's output isn't JSON") from None
    text = data.get("text") if isinstance(data, dict) else None
    title = data.get("title") if isinstance(data, dict) else None
    if not isinstance(text, str):
        raise ExtractionError("trafilatura's output has no text")
    if not text.strip():
        return None
    if not isinstance(title, str) or not title.strip():
        title = None
    return ExtractedText(text=text, title=title, raw=result.stdout)


def exec_trafilatura(
    argv: Sequence[str], page: bytes, timeout: float
) -> subprocess.CompletedProcess[bytes]:
    # trafilatura's stderr (warnings, "file size" notes) goes to the wrapper's stderr, which vante
    # keeps as an artifact; its stdout is the JSON the wrapper reads. It gets a minimal
    # environment: it fetches nothing, so it has no use for ADAPTER_PROXY. urllib3, which it
    # imports but doesn't use here, warns about its missing SOCKS support on every start.
    env = {
        "HOME": os.environ.get("HOME", "/tmp"),  # noqa: S108 - the container's own tmpfs
        "PYTHONWARNINGS": "ignore::Warning:urllib3.contrib.socks",
    }
    return subprocess.run(  # noqa: S603 - a fixed argv, the page goes on stdin
        argv, input=page, stdout=subprocess.PIPE, env=env, timeout=timeout, check=False
    )

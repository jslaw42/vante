"""One subfinder run: its command line, its time limit, and what its statistics say."""

import json
import math
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

from adapters.shared.contract import WrapperError
from subfinder import note

SUBFINDER = "/usr/local/bin/subfinder"
RAW_OUTPUT = "subfinder.jsonl"
"""subfinder's `-oJ` output, as kept in `/artifacts`."""
_DEFAULT_CONCURRENCY = 10

type Subfinder = Callable[[Sequence[str], float], subprocess.CompletedProcess[bytes]]
"""Runs subfinder with an argv and timeout (seconds), returning its exit status and stderr."""

_STATS_HEADER = re.compile(r"\bSource\s+Duration\s+Results\s+Requests\s+Errors\b")
_STATS_ROW = re.compile(
    r"^\s*(?P<source>[A-Za-z0-9_-]+)\s+\S+\s+(?P<results>\d+)\s+(?P<requests>\d+)\s+(?P<errors>\d+)\s*$"
)
_FINISHED_DOMAIN = re.compile(
    r"\[INF\]\s+(?:Found \d+ subdomains for|Printing source statistics for)\s+(\S+)"
)


def run_subfinder(
    domains: list[str],
    proxy: str,
    timeout_seconds: float,
    tmp: Path,
    subfinder: Subfinder,
) -> bytes:
    """Run subfinder for `domains` into a temp `-oJ` file, enforcing `timeout_seconds`."""
    if not domains:
        return b""
    try:
        with tempfile.TemporaryDirectory(dir=tmp) as work:
            output_file = Path(work) / RAW_OUTPUT
            argv = _command(domains, proxy, timeout_seconds, output_file)
            try:
                result = subfinder(argv, timeout_seconds)
            except subprocess.TimeoutExpired as exc:
                stderr_text = _relay(exc.stderr)
                return _partial_output(output_file, domains, timeout_seconds, stderr_text)
            stderr_text = _relay(result.stderr)
            if result.returncode != 0:
                raise WrapperError(f"subfinder exited with status {result.returncode}")
            raw = output_file.read_bytes() if output_file.exists() else b""
    except OSError as error:
        raise WrapperError(f"subfinder execution failed: {error}") from None
    if not raw.strip() and _all_sources_failed(stderr_text):
        raise WrapperError("subfinder returned no results and every source failed")
    return raw


def _command(
    domains: list[str], proxy: str, timeout_seconds: float, output_file: Path
) -> list[str]:
    """subfinder's argv, once the files it names are written beside `output_file`."""
    waves = math.ceil(len(domains) / _DEFAULT_CONCURRENCY)
    max_time_minutes = max(1, int(timeout_seconds // (60 * waves)))
    domain_list = output_file.with_name("domains.txt")
    domain_list.write_text("".join(f"{domain}\n" for domain in domains))
    # -duc: no update check, which would call ProjectDiscovery from the subject's run.
    # -stats: prints per-source request/error tables to stderr (without leaking proxy
    # credentials) so we can distinguish "every source failed" from a real empty result.
    # -o <file>: persists JSONL as it streams so partial results survive a timeout.
    argv = [
        SUBFINDER,
        "-dL",
        str(domain_list),
        "-oJ",
        "-o",
        str(output_file),
        "-stats",
        "-nc",
        "-duc",
        "-max-time",
        str(max_time_minutes),
    ]
    if proxy:
        # The proxy URL may carry credentials, so it goes in subfinder's flag config
        # file, not argv, which the host's process list shows (ADR-0020). A JSON string
        # is a YAML string too.
        # Note: subfinder's `crtsh` source tries a direct Postgres connection before
        # falling back to HTTP through the proxy — safe because ADR-0021 isolates
        # proxied containers on `--network internal` with `--dns 127.0.0.1`. Also note
        # that upstream subfinder sets `InsecureSkipVerify: true` on its HTTP client.
        config = output_file.with_name("config.yaml")
        config.write_text(f"proxy: {json.dumps(proxy)}\n")
        argv += ["-config", str(config)]
    return argv


def _partial_output(
    output_file: Path, domains: list[str], timeout_seconds: float, stderr: str
) -> bytes:
    """What a run that timed out had already written, noting the domains it hadn't finished."""
    partial = _complete_lines(output_file.read_bytes() if output_file.exists() else b"")
    if not partial.strip():
        raise WrapperError(
            f"subfinder timed out after {timeout_seconds:g}s with no results"
        ) from None
    unfinished = _unfinished_domains(domains, stderr)
    if unfinished:
        note(
            f"subfinder timed out after {timeout_seconds:g}s; keeping partial output; "
            f"unfinished domains: {', '.join(unfinished)}"
        )
    else:
        note(f"subfinder timed out after {timeout_seconds:g}s; keeping partial output")
    return partial


def exec_subfinder(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
    # Capture stderr so we can relay it to the wrapper's stderr (which vante stores as an
    # artifact) and inspect `-stats` tables; discard stdout so subfinder never pollutes our
    # JSONL contract stream.
    return subprocess.run(  # noqa: S603
        argv,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )


def _relay(stderr: bytes | str | None) -> str:
    """subfinder's stderr as text, once the wrapper's own stderr has it too."""
    text = stderr.decode(errors="replace") if isinstance(stderr, bytes) else stderr or ""
    if text:
        sys.stderr.write(text)
    return text


def _complete_lines(raw: bytes) -> bytes:
    """Keep only complete newline-terminated lines, dropping a truncated trailing fragment."""
    if not raw or raw.endswith(b"\n"):
        return raw
    last_newline = raw.rfind(b"\n")
    return b"" if last_newline == -1 else raw[: last_newline + 1]


def _unfinished_domains(domains: Sequence[str], stderr: str) -> list[str]:
    finished = {
        match.group(1).lower().removesuffix(".") for match in _FINISHED_DOMAIN.finditer(stderr)
    }
    return [domain for domain in domains if domain not in finished]


def _all_sources_failed(stderr: str) -> bool:
    """True when subfinder's `-stats` tables show every active source errored."""
    attempted = 0
    failed = 0
    in_table = False
    for line in stderr.splitlines():
        if _STATS_HEADER.search(line):
            in_table = True
            continue
        if not in_table:
            continue
        stripped = line.strip()
        if not stripped:
            in_table = False
            continue
        if set(stripped) <= {"─", "-"}:
            continue
        match = _STATS_ROW.match(line)
        if match is None:
            in_table = False
            continue
        requests = int(match["requests"])
        errors = int(match["errors"])
        if requests > 0 or errors > 0:
            attempted += 1
            if errors >= requests:
                failed += 1
    return attempted > 0 and failed == attempted

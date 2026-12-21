"""The maigret adapter's wrapper: vante's adapter contract around maigret (ADR-0020).

The image runs `main()`, which reads an `AdapterInput` on stdin and runs maigret once per input
username over the top sites of the site database baked into the image (`top_sites`, 500 by
default), never updating it and never searching the usernames maigret extracts from profiles.
maigret's ndjson reports, one line per claimed profile, are kept together in `/artifacts`, and
the wrapper writes contract records on stdout: the header, the artifact, and per username:

- for a high-confidence profile, a Platform and the fact `has_account_on` from the username,
  with the profile URL as an attribute, and, when maigret extracted a stable account ID, an
  Account that `uses_alias` the username;
- for a medium-confidence profile, the same `has_account_on` as a claim with confidence 0.6;
- nothing for a low-confidence profile, or one found by a similar-name search: those stay in
  the artifact only;
- an outcome record for each username maigret couldn't search.

A handle on a platform says nothing about who uses it, so nothing here names a person.

Stdlib-only, so it runs on the shared Python base as is, and importing it has no side
effects: host pytest imports it as `adapters.maigret.wrapper` for the golden tests.
"""

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO
from urllib.parse import urlsplit

CONTRACT_VERSION = "1.2"
"""The adapter contract version this wrapper writes. vante takes any 1.x minor up to its own."""

NAME = "maigret"
MAIGRET = "/opt/maigret/bin/maigret"
RAW_OUTPUT = "maigret.jsonl"
"""maigret's ndjson reports, one per username, concatenated as kept in `/artifacts`."""

DEFAULT_TIMEOUT_SECONDS = 840.0
"""Default budget for the whole run, leaving headroom under the 900 s manifest timeout."""
DEFAULT_TOP_SITES = 500
"""How many of the database's top-ranked sites maigret checks unless `top_sites` says otherwise."""
MEDIUM_CONFIDENCE = 0.6
"""The confidence of the claim a medium-confidence profile becomes."""

_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})

# What vante takes as a Username (vante.schema.normalize_username) once one leading `@` is gone.
_NOT_IN_HANDLE = frozenset("@:/")
# What vante takes as a Platform name and an Account's platform part.
_PLATFORM = re.compile(r"[a-z0-9][a-z0-9._-]*")

# Account IDs in maigret's `status.ids` that identify the account rather than describe it. `uid`
# is the ID on the site that was checked; the others are maigret's own searchable ID types and
# the IDs socid-extractor names after their platform, which may differ from the site's name.
_SITE_ID = "uid"
_PLATFORM_IDS = {
    "gaia_id": "google",
    "vk_id": "vk",
    "ok_id": "ok",
    "yandex_public_id": "yandex",
    "steam_id": "steam",
    "wikimapia_uid": "wikimapia",
    "uidme_uguid": "uid.me",
    "yelp_userid": "yelp",
    "orcid": "orcid",
    "qq_id": "qq",
    "bilibili_id": "bilibili",
    "twitch_channel_id": "twitch",
    "youtube_channel_id": "youtube",
    "tiktok_id": "tiktok",
    "weibo_id": "weibo",
    "mal_uid": "myanimelist",
}

type Record = dict[str, object]


@dataclass(frozen=True)
class MaigretExit:
    """How one maigret run ended."""

    returncode: int
    stderr: bytes = b""
    timed_out: bool = False
    """maigret ran into its deadline and was killed. It writes a username's report only once
    the search is done, so it left none."""


type Maigret = Callable[[Sequence[str], Path, float], MaigretExit]
"""Runs maigret with an argv, in a working directory, within a timeout (seconds)."""


@dataclass(frozen=True)
class _Settings:
    timeout_seconds: float
    top_sites: int


@dataclass(frozen=True)
class _Profile:
    """One claimed profile worth recording: a username's account on a platform."""

    subject: str
    platform: str
    site: str
    url: str
    high: bool
    account: str | None


class WrapperError(Exception):
    """The adapter run failed. `main()` reports it on stderr and exits non-zero."""


def run(
    stdin: TextIO,
    stdout: TextIO,
    *,
    env: Mapping[str, str],
    artifacts: Path,
    tmp: Path,
    maigret: Maigret | None = None,
) -> None:
    """One adapter run: read an `AdapterInput` from `stdin` and write JSONL to `stdout`.

    The raw output goes to `artifacts` (the container's `/artifacts` run directory), and
    maigret's settings file and reports live in a temporary directory under `tmp`. From `env`
    it takes `ADAPTER_VERSION` for the header, and, when set, `ADAPTER_PROXY`, the proxy
    maigret must use, and `ADAPTER_REPLAY`, a file of recorded ndjson reports to use instead
    of running maigret (for the image's smoke test). `maigret` replaces the real tool in tests.

    Raises `WrapperError`, having written no records, when the run can't be done.
    """
    version = env.get("ADAPTER_VERSION", "")
    if not version:
        raise WrapperError("ADAPTER_VERSION isn't set")
    inputs, settings = _read_input(stdin)
    replay = env.get("ADAPTER_REPLAY")
    failed: list[str] = []
    if replay is not None:
        try:
            raw = Path(replay).read_bytes()
        except OSError as error:
            raise WrapperError(f"could not read ADAPTER_REPLAY {replay!r}: {error}") from None
    else:
        proxy = env.get("ADAPTER_PROXY", "")
        if proxy:
            _validate_proxy(proxy)
        raw, failed = _run_maigret(inputs, proxy, settings, tmp, maigret or _exec_maigret)
    records = list(_records(raw, inputs))
    try:
        (artifacts / RAW_OUTPUT).write_bytes(raw)
    except OSError as error:
        raise WrapperError(f"could not write {RAW_OUTPUT} to /artifacts: {error}") from None
    header: Record = {
        "kind": "header",
        "contract_version": CONTRACT_VERSION,
        "adapter": {"name": NAME, "version": version},
    }
    artifact: Record = {
        "kind": "artifact",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "path": RAW_OUTPUT,
        "media_type": "application/x-ndjson",
    }
    outcomes: list[Record] = [
        {"kind": "outcome", "subject": subject, "status": "failed"} for subject in failed
    ]
    for record in [header, artifact, *records, *outcomes]:
        stdout.write(json.dumps(record, separators=(",", ":")) + "\n")


def _read_input(stdin: TextIO) -> tuple[dict[str, str], _Settings]:
    """The input handles as maigret gets them, each with its vante ID, and the run's settings."""
    try:
        data = json.load(stdin)
    except ValueError as error:
        raise WrapperError(f"stdin is not an AdapterInput: {error}") from None
    version = data.get("contract_version") if isinstance(data, dict) else None
    entities = data.get("inputs") if isinstance(data, dict) else None
    settings = data.get("settings", {}) if isinstance(data, dict) else None
    if (
        not isinstance(version, str)
        or not isinstance(entities, list)
        or not isinstance(settings, dict)
        or not all(_is_input_entity(entity) for entity in entities)
    ):
        raise WrapperError("stdin is not an AdapterInput")
    if version.partition(".")[0] != CONTRACT_VERSION.partition(".")[0]:
        raise WrapperError(
            f"contract version {version} isn't supported; this wrapper speaks {CONTRACT_VERSION}"
        )
    parsed = _Settings(
        timeout_seconds=_positive_number(settings, "timeout_seconds", DEFAULT_TIMEOUT_SECONDS),
        top_sites=_positive_integer(settings, "top_sites", DEFAULT_TOP_SITES),
    )
    inputs: dict[str, str] = {}
    for entity in entities:
        if entity["type"] != "username":
            raise WrapperError(f"maigret takes usernames, not {entity['type']}")
        handle = entity["value"].strip().removeprefix("@")
        if not handle or any(
            char.isspace() or not char.isprintable() or char in _NOT_IN_HANDLE for char in handle
        ):
            raise WrapperError(f"invalid input username {entity['value']!r}")
        inputs[handle] = entity["id"]
    return inputs, parsed


def _is_input_entity(entity: object) -> bool:
    return isinstance(entity, dict) and all(
        isinstance(entity.get(key), str) for key in ("id", "type", "value")
    )


def _positive_number(settings: Mapping[str, object], key: str, default: float) -> float:
    if key not in settings:
        return default
    raw = settings[key]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise WrapperError(f"settings.{key} must be a positive number")
    try:
        value = float(raw)
    except OverflowError:
        raise WrapperError(f"settings.{key} must be a positive number") from None
    if not math.isfinite(value) or value <= 0:
        raise WrapperError(f"settings.{key} must be a positive number")
    return value


def _positive_integer(settings: Mapping[str, object], key: str, default: int) -> int:
    if key not in settings:
        return default
    raw = settings[key]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise WrapperError(f"settings.{key} must be a positive integer")
    return raw


def _validate_proxy(proxy: str) -> None:
    """Refuse an `ADAPTER_PROXY` maigret couldn't use, without echoing its credentials."""
    if any(ch.isspace() or not ch.isprintable() for ch in proxy):
        raise WrapperError("ADAPTER_PROXY is not a valid proxy URL")
    try:
        parts = urlsplit(proxy)
        _ = parts.port
    except ValueError:
        raise WrapperError("ADAPTER_PROXY is not a valid proxy URL") from None
    if parts.scheme not in _PROXY_SCHEMES or parts.hostname is None or parts.hostname == "":
        raise WrapperError("ADAPTER_PROXY is not a valid proxy URL")


def _run_maigret(
    inputs: Mapping[str, str],
    proxy: str,
    settings: _Settings,
    tmp: Path,
    maigret: Maigret,
) -> tuple[bytes, list[str]]:
    """Run maigret once per handle and return its reports and the vante IDs it couldn't search.

    The run's budget is shared out as it goes: each handle gets an equal part of what is left.
    """
    deadline = time.monotonic() + settings.timeout_seconds
    raw = b""
    failed: list[str] = []
    try:
        with tempfile.TemporaryDirectory(dir=tmp) as work:
            work_dir = Path(work)
            if proxy:
                # The proxy URL may carry credentials, so it goes in the settings file maigret
                # reads from its working directory, not in argv, which the host's process list
                # shows (ADR-0020). maigret's `--proxy` defaults to `proxy_url`.
                (work_dir / "settings.json").write_text(json.dumps({"proxy_url": proxy}))
            handles = list(inputs)
            for index, handle in enumerate(handles):
                budget = (deadline - time.monotonic()) / (len(handles) - index)
                if budget <= 0:
                    _note(f"no time left to search {handle!r}")
                    failed.append(inputs[handle])
                    continue
                report = _search(
                    handle,
                    index,
                    settings.top_sites,
                    budget,
                    work_dir,
                    maigret,
                    proxied=bool(proxy),
                )
                if report is None:
                    failed.append(inputs[handle])
                else:
                    raw += report
    except OSError as error:
        raise WrapperError(f"maigret execution failed: {error}") from None
    return raw, failed


def _search(
    handle: str,
    index: int,
    top_sites: int,
    budget: float,
    work_dir: Path,
    maigret: Maigret,
    *,
    proxied: bool,
) -> bytes | None:
    """maigret's ndjson report for `handle`, or `None` when it left none."""
    reports = work_dir / f"reports-{index}"
    argv = [
        MAIGRET,
        # The site database baked into the image, never one fetched at run time.
        "--no-autoupdate",
        # Only the input username: the usernames and IDs maigret extracts from the profiles
        # it finds are pivots for the analyst to decide, not for this run to follow.
        "--no-recursion",
        "--no-progressbar",
        "--no-color",
        "--top-sites",
        str(top_sites),
        "--json",
        "ndjson",
        "--folderoutput",
        str(reports),
        # A handle starting with `-` is a username, not an option.
        "--",
        handle,
    ]
    result = maigret(argv, work_dir, budget)
    # vante persists stderr. Proxy errors can include the URL or decoded credentials.
    if result.stderr and not proxied:
        sys.stderr.write(result.stderr.decode(errors="replace"))
    if result.timed_out:
        _note(f"maigret timed out on {handle!r} after {budget:.0f}s")
        return None
    files = sorted(reports.glob("*.json")) if reports.is_dir() else []
    if not files:
        _note(f"maigret left no report for {handle!r} (exit status {result.returncode})")
        return None
    if result.returncode != 0:
        _note(f"maigret exited with status {result.returncode} after its report on {handle!r}")
    return b"".join(_ending_in_newline(path.read_bytes()) for path in files)


def _exec_maigret(argv: Sequence[str], cwd: Path, timeout: float) -> MaigretExit:
    """Run maigret, killing it at `timeout`.

    stdout is discarded: it repeats the report as text, and maigret prints the proxy URL there.
    """
    try:
        result = subprocess.run(  # noqa: S603
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        stderr = error.stderr if isinstance(error.stderr, bytes) else b""
        return MaigretExit(-1, stderr, timed_out=True)
    return MaigretExit(result.returncode, result.stderr)


def _ending_in_newline(raw: bytes) -> bytes:
    return raw if not raw or raw.endswith(b"\n") else raw + b"\n"


def _records(raw: bytes, inputs: Mapping[str, str]) -> Iterator[Record]:
    """The records for every profile worth recording, the strongest per username and platform."""
    best: dict[tuple[str, str], _Profile] = {}
    accounts: dict[tuple[str, str], None] = {}
    for number, line in enumerate(raw.decode(errors="replace").splitlines(), start=1):
        if not line.strip():
            continue
        profile = _profile(line, number, inputs)
        if profile is None:
            continue
        key = (profile.subject, profile.platform)
        if key not in best or (profile.high and not best[key].high):
            best[key] = profile
        if profile.high and profile.account is not None:
            accounts[(profile.subject, profile.account)] = None
    platforms: dict[str, str] = {}
    for profile in best.values():
        if profile.platform not in platforms:
            platforms[profile.platform] = f"p{len(platforms) + 1}"
            yield {
                "kind": "entity",
                "ref": platforms[profile.platform],
                "type": "platform",
                "value": profile.platform,
            }
        relation: Record = {
            "kind": "relation",
            "type": "has_account_on",
            "source": {"id": profile.subject},
            "target": {"ref": platforms[profile.platform]},
            "attributes": {"profile_url": profile.url, "site": profile.site},
        }
        if profile.high:
            yield relation
        else:
            yield {
                "kind": "claim",
                "asserts": relation,
                "confidence": MEDIUM_CONFIDENCE,
                "rationale": (
                    f"maigret rated the {profile.site} profile at {profile.url} medium "
                    "confidence: the page matched a profile marker, but the check can't rule "
                    "out a page every username gets."
                ),
            }
    for number, (subject, account) in enumerate(accounts, start=1):
        yield {"kind": "entity", "ref": f"a{number}", "type": "account", "value": account}
        yield {
            "kind": "relation",
            "type": "uses_alias",
            "source": {"ref": f"a{number}"},
            "target": {"id": subject},
        }


def _profile(line: str, number: int, inputs: Mapping[str, str]) -> _Profile | None:
    """The profile on one line of a report, or `None` when it isn't worth recording."""
    try:
        row: object = json.loads(line)
    except ValueError:
        row = None
    if not isinstance(row, dict):
        raise WrapperError(f"unexpected maigret output on line {number}: {line[:200]!r}")
    site = _dict(row.get("site"))
    status = _dict(row.get("status"))
    site_name = row.get("sitename")
    username = row.get("username")
    if not isinstance(site_name, str) or not isinstance(username, str):
        raise WrapperError(f"unexpected maigret output on line {number}: {line[:200]!r}")
    if username not in inputs:
        raise WrapperError(
            f"unexpected maigret output on line {number}: {username!r} isn't an input"
        )
    if status.get("status") != "Claimed" or row.get("is_similar") or site.get("similarSearch"):
        return None
    confidence = _confidence(row, site, status)
    if confidence not in ("high", "medium"):
        return None
    platform = _platform_name(site_name)
    url = status.get("url") or row.get("url_user")
    if platform is None or not isinstance(url, str) or not url:
        _note(f"left out the {site_name!r} profile: vante wouldn't take it as a platform")
        return None
    high = confidence == "high"
    return _Profile(
        subject=inputs[username],
        platform=platform,
        site=site_name,
        url=url,
        high=high,
        account=_account(platform, _dict(status.get("ids"))) if high else None,
    )


def _dict(value: object) -> dict[str, object]:
    return {str(key): item for key, item in value.items()} if isinstance(value, dict) else {}


def _confidence(row: dict[str, object], site: dict[str, object], status: dict[str, object]) -> str:
    """How much evidence stands behind a claimed profile: `high`, `medium` or `low`.

    Use maigret's own rating when present in `status.confidence`. For those without it, this
    applies the same rule to what the report holds: profile data extracted from the page, or
    a 2xx page that passed both a profile marker and a "not found" text, is high; a 2xx page
    that passed a profile marker only is medium; anything else is low. maigret also rates a
    page that names the user medium, which the report can't show, so such a page counts as
    low here.
    """
    stated = status.get("confidence")
    if stated is not None:
        return str(stated)
    if status.get("ids"):
        return "high"
    http_status = row.get("http_status")
    if (
        isinstance(http_status, bool)
        or not isinstance(http_status, int)
        or not 200 <= http_status < 300
    ):
        return "low"
    check = site.get("checkType")
    if site.get("presenseStrs") and check in ("message", "response_url"):
        return "high" if site.get("absenceStrs") and check == "message" else "medium"
    return "low"


def _platform_name(site_name: str) -> str | None:
    """vante's Platform name for a maigret site: its name in lowercase ASCII, `-` for the rest.

    `GitHub` is `github` and `Lemmy World` is `lemmy-world`; a subdomain site such as
    `{username}.tilda.ws` is `tilda.ws`. vante maps known aliases, such as `x`, itself.
    """
    name = site_name.replace("{username}.", "")
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    name = re.sub(r"[^a-z0-9._-]+", "-", name).strip("-._")
    return name if _PLATFORM.fullmatch(name) else None


def _account(platform: str, ids: Mapping[str, object]) -> str | None:
    """The Account `<platform>:<ID>` for the profile's stable account ID, if maigret found one."""
    candidates = [(_SITE_ID, platform), *_PLATFORM_IDS.items()]
    for key, namespace in candidates:
        value = ids.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            continue
        account_id = str(value).strip()
        if account_id and not any(ch.isspace() or not ch.isprintable() for ch in account_id):
            return f"{namespace}:{account_id}"
    return None


def _note(message: str) -> None:
    print(f"maigret adapter: {message}", file=sys.stderr)


def main() -> int:
    """The image's entrypoint: one run on the container's stdio, `/artifacts` and `/tmp`."""
    try:
        run(
            sys.stdin,
            sys.stdout,
            env=os.environ,
            artifacts=Path("/artifacts"),
            tmp=Path("/tmp"),  # noqa: S108 - the container's own tmpfs
        )
    except WrapperError as error:
        _note(str(error))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

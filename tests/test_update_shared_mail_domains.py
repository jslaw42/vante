"""Tests for `.github/scripts/update_shared_mail_domains.py`, offline: parsing and rendering."""

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from vante.adapters.email_domain import (
    SHARED_MAIL_DOMAINS,
    SNAPSHOT_LISTS,
    read_shared_mail_list,
)

SCRIPT = Path(__file__).parents[1] / ".github" / "scripts" / "update_shared_mail_domains.py"
COMMIT = "c" * 40


@pytest.fixture(scope="module")
def script() -> Any:
    spec = importlib.util.spec_from_file_location("update_shared_mail_domains", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_provider_domains_are_read_from_every_providers_domain_list(script: Any) -> None:
    content = json.dumps(
        [
            {"name": "Gmail", "domains": [{"domain": "gmail.com", "mxRecords": []}]},
            {"name": "Yahoo", "domains": [{"domain": "yahoo.com"}, {"domain": "ymail.com"}]},
        ]
    ).encode()

    assert script.provider_domains(content) == ["gmail.com", "yahoo.com", "ymail.com"]


def test_blocklist_domains_skip_blank_lines_and_comments(script: Any) -> None:
    content = b"# a comment\n0-mail.com\n\nmailinator.com  # trailing\n"

    assert script.blocklist_domains(content) == ["0-mail.com", "mailinator.com"]


def test_domains_are_normalized_sorted_and_deduplicated_and_bad_ones_reported(
    script: Any,
) -> None:
    kept, dropped = script.normalized(["Mailinator.com", "0-mail.com", "mailinator.com.", "a b"])

    assert kept == ["0-mail.com", "mailinator.com"]
    assert dropped == ["a b"]


def test_a_rendered_list_reads_back_as_the_adapter_reads_it(script: Any, tmp_path: Path) -> None:
    [source, _] = script.SOURCES
    path = tmp_path / f"{source.name}.txt"
    path.write_text(script.render_list(source, COMMIT, ["gmail.com", "yahoo.com"]))

    shared_list = read_shared_mail_list(path)

    assert shared_list.name == "public-email-providers-domains"
    assert shared_list.source == "https://github.com/tompec/public-email-providers-domains"
    assert shared_list.commit == COMMIT
    assert shared_list.domains == frozenset({"gmail.com", "yahoo.com"})


def test_the_script_writes_the_lists_the_adapter_loads(script: Any) -> None:
    assert tuple(source.name for source in script.SOURCES) == SNAPSHOT_LISTS
    assert script.SNAPSHOT == SHARED_MAIL_DOMAINS


def test_the_committed_snapshot_is_what_the_script_renders(script: Any) -> None:
    for source in script.SOURCES:
        path = SHARED_MAIL_DOMAINS / f"{source.name}.txt"
        shared_list = read_shared_mail_list(path)

        rendered = script.render_list(source, shared_list.commit, sorted(shared_list.domains))

        assert path.read_text() == rendered


def test_the_notice_names_each_list_and_keeps_no_trailing_whitespace(script: Any) -> None:
    [providers, disposable] = script.SOURCES

    notice = script.render_notice(
        [(providers, COMMIT, "MIT License  \n\ntext\n"), (disposable, COMMIT, "CC0 1.0 \n")]
    )

    assert f"{providers.url} at {COMMIT}\nLicense: MIT\n" in notice
    assert f"{disposable.url} at {COMMIT}\nLicense: CC0-1.0\n" in notice
    assert "MIT License\n\ntext\n" in notice
    assert all(line == line.rstrip() for line in notice.splitlines())

"""The native email-domain adapter: an address's domain, without the network (M5 spec, People)."""

import hashlib
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest

import vante
from vante.adapters.base import AdapterScope, InputEntity, RunContext
from vante.adapters.email_domain import (
    SHARED_MAIL_DOMAINS,
    EmailDomainAdapter,
    SharedMailDomains,
    SharedMailList,
    load_shared_mail_domains,
)
from vante.schema import EntityType, VanteId, normalize_domain, parse_record, serialize_record

PROVIDERS = SharedMailList(
    name="public-email-providers-domains",
    source="https://github.com/tompec/public-email-providers-domains",
    commit="a" * 40,
    domains=frozenset({"gmail.com", "yahoo.co.uk"}),
)
DISPOSABLE = SharedMailList(
    name="disposable-email-domains",
    source="https://github.com/disposable-email-domains/disposable-email-domains",
    commit="b" * 40,
    domains=frozenset({"mailinator.com"}),
)
SHARED = SharedMailDomains(lists=(PROVIDERS, DISPOSABLE))


def refuse_requests(request: httpx2.Request) -> httpx2.Response:
    raise AssertionError(f"the email-domain adapter sent a request: {request.url}")


async def run_email_domain(
    tmp_path: Path, *addresses: str, shared: SharedMailDomains = SHARED
) -> list[dict[str, object]]:
    """Run the adapter on input emails e1, e2, ... and return its records as parsed JSONL."""
    inputs = [
        InputEntity(id=VanteId.parse(f"e{n}"), type=EntityType.EMAIL, value=address)
        for n, address in enumerate(addresses, start=1)
    ]
    tmp_path.mkdir(exist_ok=True)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(refuse_requests)) as http:
        context = RunContext(inputs=inputs, artifact_dir=tmp_path, http=http, settings=None)
        adapter = EmailDomainAdapter(shared)
        lines = [serialize_record(record) async for record in adapter.run(context)]
    assert [serialize_record(parse_record(line)) for line in lines] == lines
    return [json.loads(line) for line in lines]


def of_kind(records: list[dict[str, object]], kind: str) -> list[dict[str, object]]:
    return [record for record in records if record["kind"] == kind]


def capture(tmp_path: Path, records: list[dict[str, object]]) -> dict[str, Any]:
    """The run's one artifact, checked against its record, parsed."""
    [artifact] = of_kind(records, "artifact")
    content = (tmp_path / str(artifact["path"])).read_bytes()
    assert artifact["sha256"] == hashlib.sha256(content).hexdigest()
    assert artifact["media_type"] == "application/json"
    return json.loads(content)


async def test_an_address_records_its_domain_and_in_domain(tmp_path: Path) -> None:
    records = await run_email_domain(tmp_path, "jane@acme.com")

    assert of_kind(records, "entity") == [
        {
            "kind": "entity",
            "ref": "domain-1",
            "type": "domain",
            "value": "acme.com",
            "attributes": {},
        }
    ]
    assert of_kind(records, "relation") == [
        {
            "kind": "relation",
            "type": "in_domain",
            "source": {"id": "e1"},
            "target": {"ref": "domain-1"},
            "attributes": {},
        }
    ]


async def test_output_starts_with_a_header_naming_the_adapter_at_vantes_version(
    tmp_path: Path,
) -> None:
    records = await run_email_domain(tmp_path, "jane@acme.com")

    assert records[0] == {
        "kind": "header",
        "contract_version": "1.3",
        "adapter": {"name": "email-domain", "version": vante.__version__},
    }


async def test_addresses_at_one_domain_share_its_entity(tmp_path: Path) -> None:
    records = await run_email_domain(tmp_path, "jane@acme.com", "bob@ACME.com", "eve@acme.org")

    assert [e["value"] for e in of_kind(records, "entity")] == ["acme.com", "acme.org"]
    assert [(r["source"], r["target"]) for r in of_kind(records, "relation")] == [
        ({"id": "e1"}, {"ref": "domain-1"}),
        ({"id": "e2"}, {"ref": "domain-1"}),
        ({"id": "e3"}, {"ref": "domain-2"}),
    ]


async def test_an_internationalized_domain_is_recorded_in_punycode(tmp_path: Path) -> None:
    records = await run_email_domain(tmp_path, "jane@bücher.example")

    assert [e["value"] for e in of_kind(records, "entity")] == ["xn--bcher-kva.example"]


@pytest.mark.parametrize(
    ("address", "domain", "listed"),
    [
        ("jane@gmail.com", "gmail.com", "public-email-providers-domains"),
        ("jane@yahoo.co.uk", "yahoo.co.uk", "public-email-providers-domains"),
        ("jane@mailinator.com", "mailinator.com", "disposable-email-domains"),
        ("jane@GMAIL.com", "gmail.com", "public-email-providers-domains"),
    ],
)
async def test_shared_mail_domains_are_skipped_and_named_in_the_run(
    tmp_path: Path, address: str, domain: str, listed: str
) -> None:
    records = await run_email_domain(tmp_path, address)

    assert of_kind(records, "entity") == []
    assert of_kind(records, "relation") == []
    assert of_kind(records, "outcome") == []
    [entry] = capture(tmp_path, records)["addresses"]
    assert entry == {
        "id": "e1",
        "email": address,
        "domain": domain,
        "skipped": {"shared_mail_domain": domain, "list": listed},
    }


async def test_only_the_shared_addresses_of_a_batch_are_skipped(tmp_path: Path) -> None:
    records = await run_email_domain(tmp_path, "jane@gmail.com", "jane@acme.com")

    assert of_kind(records, "relation") == [
        {
            "kind": "relation",
            "type": "in_domain",
            "source": {"id": "e2"},
            "target": {"ref": "domain-1"},
            "attributes": {},
        }
    ]
    assert capture(tmp_path, records)["addresses"] == [
        {
            "id": "e1",
            "email": "jane@gmail.com",
            "domain": "gmail.com",
            "skipped": {
                "shared_mail_domain": "gmail.com",
                "list": "public-email-providers-domains",
            },
        },
        {"id": "e2", "email": "jane@acme.com", "domain": "acme.com"},
    ]


@pytest.mark.parametrize("domain", ["notgmail.com", "acme.mailinator.com"])
async def test_only_a_listed_name_itself_is_skipped(tmp_path: Path, domain: str) -> None:
    # The lists name the subdomains they mean; a subdomain of a listed dynamic DNS domain,
    # for example, has its own holder.
    records = await run_email_domain(tmp_path, f"jane@{domain}")

    assert [e["value"] for e in of_kind(records, "entity")] == [domain]


async def test_the_artifact_names_the_lists_that_decided(tmp_path: Path) -> None:
    records = await run_email_domain(tmp_path, "jane@acme.com")

    assert capture(tmp_path, records)["lists"] == [
        {"name": PROVIDERS.name, "source": PROVIDERS.source, "commit": PROVIDERS.commit},
        {"name": DISPOSABLE.name, "source": DISPOSABLE.source, "commit": DISPOSABLE.commit},
    ]


@pytest.mark.parametrize("invalid", ["not-an-address", "a@b@acme.com", "a b@acme.com"])
async def test_an_invalid_address_fails_only_its_subject(tmp_path: Path, invalid: str) -> None:
    records = await run_email_domain(tmp_path, invalid, "jane@acme.com")

    assert of_kind(records, "outcome") == [{"kind": "outcome", "subject": "e1", "status": "failed"}]
    assert [r["source"] for r in of_kind(records, "relation")] == [{"id": "e2"}]


def test_the_manifest_declares_a_passive_batch_adapter_without_network() -> None:
    manifest = EmailDomainAdapter().manifest

    assert manifest.name == "email-domain"
    assert manifest.accepts == frozenset({EntityType.EMAIL})
    assert manifest.produces == frozenset({EntityType.DOMAIN})
    assert manifest.scope is AdapterScope.PASSIVE
    assert manifest.batch
    assert not manifest.network
    assert manifest.timeout <= timedelta(minutes=1)
    assert manifest.required_keys == frozenset()


def test_the_shipped_snapshot_lists_public_providers_and_disposable_domains() -> None:
    shared = load_shared_mail_domains()

    assert [shared_list.name for shared_list in shared.lists] == [
        "public-email-providers-domains",
        "disposable-email-domains",
    ]
    for domain, listed in [
        ("gmail.com", "public-email-providers-domains"),
        ("outlook.com", "public-email-providers-domains"),
        ("mailinator.com", "disposable-email-domains"),
    ]:
        found = shared.find(domain)
        assert found is not None
        assert found.name == listed
    assert shared.find("acme.com") is None
    for shared_list in shared.lists:
        assert len(shared_list.commit) == 40
        assert len(shared_list.domains) > 100


def test_every_shipped_domain_is_normalized_sorted_and_unique() -> None:
    for path in sorted(SHARED_MAIL_DOMAINS.glob("*.txt")):
        domains = [
            line for line in path.read_text().splitlines() if line and not line.startswith("#")
        ]
        assert domains == sorted(set(domains)), path.name
        assert all(normalize_domain(domain) == domain for domain in domains), path.name


def test_the_snapshot_ships_both_lists_notices() -> None:
    notice = (SHARED_MAIL_DOMAINS / "NOTICE").read_text()

    assert "MIT License" in notice
    assert "Copyright (c) 2023 thomas.io" in notice
    assert "Permission is hereby granted, free of charge" in notice
    assert "CC0 1.0 Universal" in notice

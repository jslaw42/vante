"""Ingest's checks of relations: their endpoints, and what each type may link."""

from pathlib import Path

import pytest
from ingest_support import ACME, header, metadata, ref, refused, seed

from vante.adapters.base import InputEntity
from vante.ingest import ingest
from vante.schema import (
    EntityRecord,
    EntityType,
    IdEndpoint,
    RelationRecord,
    RelationType,
    VanteId,
)
from vante.store import (
    Store,
    StoredRelation,
)


async def test_relations_link_refs_and_input_entities_even_before_the_ref_is_defined(
    store: Store, artifact_dir: Path
) -> None:
    acme = await seed(store, EntityType.DOMAIN, "acme.com")

    summary = await ingest(
        store,
        metadata((acme,)),
        [
            header(),
            RelationRecord(
                type=RelationType.RESOLVES_TO,
                source=IdEndpoint(id=acme.id),
                target=ref("ip"),
                attributes={"ttl": 300},
            ),
            RelationRecord(
                type=RelationType.ALIAS_OF, source=ref("www"), target=IdEndpoint(id=acme.id)
            ),
            EntityRecord(ref="ip", type=EntityType.IP, value="192.0.2.1"),
            EntityRecord(ref="www", type=EntityType.DOMAIN, value="www.acme.com"),
        ],
        artifact_dir=artifact_dir,
    )

    ip, www = summary.new_entities
    assert await store.relations_of(acme.id) == [
        StoredRelation(
            type=RelationType.RESOLVES_TO,
            source=acme.id,
            target=ip,
            attributes={"ttl": 300},
            evidence=(summary.evidence,),
        ),
        StoredRelation(
            type=RelationType.ALIAS_OF,
            source=www,
            target=acme.id,
            attributes={},
            evidence=(summary.evidence,),
        ),
    ]


async def test_a_relation_to_an_entity_that_is_not_an_input_of_the_run_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    acme = await seed(store, EntityType.DOMAIN, "acme.com")
    other = await seed(store, EntityType.DOMAIN, "other.com")

    error = await refused(
        store,
        metadata((acme,)),
        [
            header(),
            EntityRecord(ref="ip", type=EntityType.IP, value="192.0.2.1"),
            RelationRecord(
                type=RelationType.RESOLVES_TO, source=IdEndpoint(id=other.id), target=ref("ip")
            ),
        ],
        artifact_dir,
    )

    assert error.line == 3
    assert f"{other.id} is not an input entity of this adapter run" in str(error)


async def test_a_relation_to_a_ref_no_entity_record_defines_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    error = await refused(
        store,
        metadata(),
        [
            header(),
            EntityRecord(ref="acme", type=EntityType.DOMAIN, value="acme.com"),
            RelationRecord(type=RelationType.RESOLVES_TO, source=ref("acme"), target=ref("ip")),
        ],
        artifact_dir,
    )

    assert error.line == 3
    assert "no entity record has the ref 'ip'" in str(error)


async def test_a_relation_between_entity_types_its_type_does_not_allow_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    acme = await seed(store, EntityType.DOMAIN, "acme.com")

    error = await refused(
        store,
        metadata((acme,)),
        [
            header(),
            EntityRecord(ref="ip", type=EntityType.IP, value="192.0.2.1"),
            RelationRecord(
                type=RelationType.RESOLVES_TO, source=ref("ip"), target=IdEndpoint(id=acme.id)
            ),
        ],
        artifact_dir,
    )

    assert error.line == 3
    assert "resolves_to is not allowed from ip to domain" in str(error)


async def test_a_subdomain_found_for_an_input_domain_is_stored_as_subdomain_of_it(
    store: Store, artifact_dir: Path
) -> None:
    acme = await seed(store, EntityType.DOMAIN, "acme.com")

    summary = await ingest(
        store,
        metadata((acme,)),
        [
            header(),
            EntityRecord(ref="api", type=EntityType.DOMAIN, value="api.dev.acme.com"),
            RelationRecord(
                type=RelationType.SUBDOMAIN_OF, source=ref("api"), target=IdEndpoint(id=acme.id)
            ),
        ],
        artifact_dir=artifact_dir,
    )

    [api] = summary.new_entities
    assert await store.relations_of(acme.id) == [
        StoredRelation(
            type=RelationType.SUBDOMAIN_OF,
            source=api,
            target=acme.id,
            attributes={},
            evidence=(summary.evidence,),
        )
    ]


@pytest.mark.parametrize(
    ("value", "why"),
    [
        ("evil.com", "evil.com is not a name under acme.com"),
        ("acme.com", "acme.com is not a name under acme.com"),
        ("notacme.com", "notacme.com is not a name under acme.com"),
    ],
)
async def test_subdomain_of_between_names_that_dont_nest_is_refused(
    store: Store, artifact_dir: Path, value: str, why: str
) -> None:
    acme = await seed(store, EntityType.DOMAIN, "acme.com")

    error = await refused(
        store,
        metadata((acme,)),
        [
            header(),
            EntityRecord(ref="other", type=EntityType.DOMAIN, value=value),
            RelationRecord(
                type=RelationType.SUBDOMAIN_OF, source=ref("other"), target=IdEndpoint(id=acme.id)
            ),
        ],
        artifact_dir,
    )

    assert error.line == 3
    assert why in str(error)


async def test_subdomain_of_from_a_domain_to_an_ip_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    acme = await seed(store, EntityType.DOMAIN, "acme.com")

    error = await refused(
        store,
        metadata((acme,)),
        [
            header(),
            EntityRecord(ref="ip", type=EntityType.IP, value="192.0.2.1"),
            RelationRecord(
                type=RelationType.SUBDOMAIN_OF, source=IdEndpoint(id=acme.id), target=ref("ip")
            ),
        ],
        artifact_dir,
    )

    assert error.line == 3
    assert "subdomain_of is not allowed from domain to ip" in str(error)


async def test_a_relation_to_an_input_entity_the_store_does_not_know_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    ghost = InputEntity(id=VanteId.parse("e99"), type=EntityType.DOMAIN, value="ghost.com")

    error = await refused(
        store,
        metadata((ghost,)),
        [
            header(),
            EntityRecord(ref="ip", type=EntityType.IP, value="192.0.2.1"),
            RelationRecord(
                type=RelationType.RESOLVES_TO, source=IdEndpoint(id=ghost.id), target=ref("ip")
            ),
        ],
        artifact_dir,
    )

    assert error.line == 3
    assert "input entity e99 is not in the store" in str(error)


async def test_exposed_in_from_anything_but_an_email_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    breach = EntityRecord(ref="breach", type=EntityType.BREACH, value="Adobe")
    exposed = RelationRecord(type=RelationType.EXPOSED_IN, source=ref("acme"), target=ref("breach"))

    error = await refused(store, metadata(), [header(), ACME, breach, exposed], artifact_dir)

    assert error.line == 4
    assert "exposed_in" in str(error)

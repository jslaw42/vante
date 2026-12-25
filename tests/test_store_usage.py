"""LLM usage records."""

import pytest
from store_support import INVESTIGATION, add_entity

from vante.schema import Entity, EntityType, IdKind, VanteId
from vante.store import Actor, NewLead, Store, StoreError, TokenUsage, UnknownIdError, UsageRecord


async def test_usage_records_llm_tokens_per_investigation_and_optional_lead(
    store: Store,
) -> None:
    domain = await add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))
    async with store.write() as tx:
        await tx.add_investigation("other")
        lead = await tx.create_lead(
            INVESTIGATION, NewLead("infra-mapper", [domain], "Map infra", Actor.BLACKBOARD)
        )
        lead_turn = await tx.record_usage(
            INVESTIGATION,
            TokenUsage(
                role="lead",
                model="anthropic:claude-sonnet-4-6",
                input_tokens=1200,
                output_tokens=350,
            ),
        )
        specialist_turn = await tx.record_usage(
            INVESTIGATION,
            TokenUsage(
                role="specialist",
                model="anthropic:claude-haiku-4-5",
                input_tokens=800,
                output_tokens=0,
            ),
            lead=lead.id,
        )
        other_turn = await tx.record_usage(
            "other",
            TokenUsage(
                role="report",
                model="anthropic:claude-sonnet-4-6",
                input_tokens=500,
                output_tokens=200,
            ),
        )

    assert isinstance(lead_turn, UsageRecord)
    assert lead_turn.investigation == INVESTIGATION
    assert lead_turn.lead is None
    assert lead_turn.role == "lead"
    assert lead_turn.model == "anthropic:claude-sonnet-4-6"
    assert lead_turn.input_tokens == 1200
    assert lead_turn.output_tokens == 350
    assert lead_turn.recorded_at.tzinfo is not None

    assert specialist_turn.lead == lead.id
    assert specialist_turn.output_tokens == 0

    assert await store.list_usage(INVESTIGATION) == [lead_turn, specialist_turn]
    assert await store.list_usage(INVESTIGATION, lead=lead.id) == [specialist_turn]
    assert await store.list_usage("other") == [other_turn]


async def test_usage_validates_inputs(store: Store) -> None:
    domain = await add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))
    async with store.write() as tx:
        await tx.add_investigation("other")
        other_lead = await tx.create_lead(
            "other", NewLead("infra-mapper", [domain], "Other inv", Actor.ANALYST)
        )

    with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
        await store.list_usage("nope")

    with pytest.raises(UnknownIdError, match="no lead l99"):
        await store.list_usage(INVESTIGATION, lead=VanteId(IdKind.LEAD, 99))

    with pytest.raises(StoreError, match="different investigation"):
        async with store.write() as tx:
            await tx.record_usage(
                INVESTIGATION,
                TokenUsage(
                    role="specialist",
                    model="anthropic:claude-haiku-4-5",
                    input_tokens=10,
                    output_tokens=5,
                ),
                lead=other_lead.id,
            )

    with pytest.raises(ValueError, match="role"):
        async with store.write() as tx:
            await tx.record_usage(
                INVESTIGATION,
                TokenUsage(
                    role=" ", model="anthropic:claude-haiku-4-5", input_tokens=10, output_tokens=5
                ),
            )

    with pytest.raises(ValueError, match="model"):
        async with store.write() as tx:
            await tx.record_usage(
                INVESTIGATION, TokenUsage(role="lead", model="", input_tokens=10, output_tokens=5)
            )

    for bad_in, bad_out in [(-1, 0), (0, -1), (True, 0), (0, False)]:
        with pytest.raises(ValueError, match="tokens"):
            async with store.write() as tx:
                await tx.record_usage(
                    INVESTIGATION,
                    TokenUsage(
                        role="lead",
                        model="anthropic:claude-haiku-4-5",
                        input_tokens=bad_in,
                        output_tokens=bad_out,
                    ),
                )


async def test_usage_keeps_the_returned_model_and_unknown_counts_apart_from_zero(
    store: Store,
) -> None:
    async with store.write() as tx:
        reported = await tx.record_usage(
            INVESTIGATION,
            TokenUsage(
                role="lead",
                model="gateway:gpt-6",
                returned_model="gpt-6-2026-11-01",
                input_tokens=0,
                output_tokens=12,
            ),
        )
        unreported = await tx.record_usage(
            INVESTIGATION,
            TokenUsage(role="lead", model="local:qwen", input_tokens=None, output_tokens=None),
        )

    assert reported.model == "gateway:gpt-6"
    assert reported.returned_model == "gpt-6-2026-11-01"
    assert (reported.input_tokens, reported.output_tokens) == (0, 12)
    assert unreported.returned_model is None
    assert (unreported.input_tokens, unreported.output_tokens) == (None, None)
    assert await store.list_usage(INVESTIGATION) == [reported, unreported]


async def test_the_latest_usage_of_a_role_skips_calls_made_for_leads(store: Store) -> None:
    domain = await add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))
    assert await store.latest_usage_outside_leads(INVESTIGATION, role="lead") is None
    async with store.write() as tx:
        await tx.add_investigation("other")
        lead = await tx.create_lead(
            INVESTIGATION, NewLead("infra-mapper", [domain], "Map infra", Actor.BLACKBOARD)
        )

        async def call(
            model: str,
            *,
            investigation: str = INVESTIGATION,
            role: str = "lead",
            lead: VanteId | None = None,
        ) -> UsageRecord:
            return await tx.record_usage(
                investigation,
                TokenUsage(role=role, model=model, input_tokens=1, output_tokens=1),
                lead=lead,
            )

        await call("acme:first")
        latest = await call("acme:second")
        await call("acme:for-a-lead", lead=lead.id)
        await call("acme:report", role="report")
        await call("acme:elsewhere", investigation="other")

    assert await store.latest_usage_outside_leads(INVESTIGATION, role="lead") == latest
    with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
        await store.latest_usage_outside_leads("nope", role="lead")

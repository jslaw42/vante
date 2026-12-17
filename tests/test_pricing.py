from decimal import Decimal

import pytest

from vante.pricing import Pricing, limit_nanodollars


def test_sonnet_call_keeps_the_quantities_and_rates_behind_its_cost() -> None:
    charge = Pricing().llm("anthropic:claude-sonnet-5-5", input_tokens=1000, output_tokens=100)

    assert charge.nanodollars == 3_000_000
    assert charge.version == "2026-12-17"
    assert [(item.kind, item.quantity, item.usd, item.per) for item in charge.items] == [
        ("input", 1000, Decimal("2"), 1_000_000),
        ("output", 100, Decimal("10"), 1_000_000),
    ]


def test_an_unknown_model_keeps_usage_but_never_inherits_a_similar_price() -> None:
    charge = Pricing().llm("anthropic:claude-sonnet-5-5-latest", input_tokens=10, output_tokens=1)
    assert charge.nanodollars is None
    assert charge.items[0].quantity == 10


def test_haiku_tier_counts_all_input_classes_but_not_output() -> None:
    def call(uncached: int) -> int | None:
        return (
            Pricing()
            .llm(
                "anthropic:claude-haiku-5-5",
                input_tokens=uncached,
                output_tokens=1,
                cache_read=1000,
                cache_write_5m=1000,
                cache_write_1h=1000,
            )
            .nanodollars
        )

    assert call(97_000) == 10_035_500
    assert call(97_001) == 50_178_000


def test_builtin_batches_are_free_but_an_unpriced_adapter_is_not() -> None:
    pricing = Pricing()
    assert pricing.adapter("dns").nanodollars == 0
    assert pricing.adapter("subfinder").nanodollars == 0
    assert pricing.adapter("other").nanodollars is None


def test_limit_must_be_exactly_representable_without_rounding() -> None:
    assert limit_nanodollars(Decimal("0")) == 0
    assert limit_nanodollars(Decimal("1.000000001")) == 1_000_000_001
    for amount in ("1.0000000001", "-0.01", "NaN", "Infinity"):
        with pytest.raises(ValueError, match="limit"):
            limit_nanodollars(Decimal(amount))


def test_negative_usage_cannot_reduce_a_charge() -> None:
    with pytest.raises(ValueError, match="quantity"):
        Pricing().llm("anthropic:claude-sonnet-5-5", input_tokens=100, output_tokens=-1)
    with pytest.raises(ValueError, match="quantity"):
        Pricing().adapter("dns", api_units=-1)


def test_opus_specialist_override_uses_its_own_rates() -> None:
    charge = Pricing().llm("anthropic:claude-opus-5-5", input_tokens=1000, output_tokens=100)
    assert charge.nanodollars == 6_000_000


def test_an_unknown_price_is_not_zero_even_with_empty_usage() -> None:
    assert Pricing().llm("unknown:model", input_tokens=0, output_tokens=0).nanodollars is None

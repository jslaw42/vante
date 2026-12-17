"""Offline prices and immutable per-operation snapshots, in USD."""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import ceil
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Rate = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
_NANODOLLARS = 1_000_000_000


def limit_nanodollars(usd: Decimal) -> int:
    """Limits must be exact; rounding up would authorise extra spend."""
    if not usd.is_finite() or usd < 0:
        raise ValueError("a limit must be finite and non-negative")
    amount = Fraction(usd) * _NANODOLLARS
    if amount.denominator != 1:
        raise ValueError("a limit cannot have more than nine decimal places")
    return amount.numerator


@dataclass(frozen=True)
class LineItem:
    kind: str
    quantity: int
    usd: Decimal | None
    per: int = 1

    def __post_init__(self) -> None:
        if type(self.quantity) is not int or self.quantity < 0:
            raise ValueError("quantity must be a non-negative integer")


@dataclass(frozen=True)
class Charge:
    source: str
    items: tuple[LineItem, ...]
    version: str = "2026-12-17"

    @property
    def nanodollars(self) -> int | None:
        total = Fraction()
        for item in self.items:
            if item.usd is None:
                return None
            total += Fraction(item.usd) * item.quantity / item.per
        return ceil(total * _NANODOLLARS)


class TokenRates(BaseModel):
    """Standard global USD per million tokens, by disjoint billing class."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    input: Rate
    output: Rate
    cache_read: Rate | None = None
    cache_write_5m: Rate | None = None
    cache_write_1h: Rate | None = None


_MODELS = {
    "anthropic:claude-opus-5-5": TokenRates(
        input=Decimal("4"),
        output=Decimal("20"),
        cache_read=Decimal("0.20"),
        cache_write_5m=Decimal("5"),
        cache_write_1h=Decimal("8"),
    ),
    "anthropic:claude-sonnet-5-5": TokenRates(
        input=Decimal("2"),
        output=Decimal("10"),
        cache_read=Decimal("0.10"),
        cache_write_5m=Decimal("2.50"),
        cache_write_1h=Decimal("4"),
    ),
    "anthropic:claude-haiku-5-5": TokenRates(
        input=Decimal("0.10"),
        output=Decimal("0.50"),
        cache_read=Decimal("0.01"),
        cache_write_5m=Decimal("0.125"),
        cache_write_1h=Decimal("0.20"),
    ),
}
_LONG_HAIKU = TokenRates(
    input=Decimal("0.50"),
    output=Decimal("2.50"),
    cache_read=Decimal("0.05"),
    cache_write_5m=Decimal("0.625"),
    cache_write_1h=Decimal("1"),
)


class AdapterRates(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    batch: Rate
    api_unit: Rate | Literal["included"] | None = None


_ADAPTERS = {name: AdapterRates(batch=Decimal(0)) for name in ("dns", "subfinder")}


class Pricing(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    models: dict[str, TokenRates] = {}
    adapters: dict[str, AdapterRates] = {}

    def adapter(self, name: str, *, api_units: int = 0) -> Charge:
        rates = self.adapters.get(name) or _ADAPTERS.get(name)
        items = [LineItem("batch", 1, rates.batch if rates else None)]
        if api_units:
            price = rates.api_unit if rates else None
            if price == "included":
                items.append(LineItem("included", api_units, Decimal(0)))
            else:
                items.append(LineItem("api_unit", api_units, price))
        return Charge(name, tuple(items))

    def llm(
        self,
        model: str,
        *,
        input_tokens: int,
        output_tokens: int,
        cache_read: int = 0,
        cache_write_5m: int = 0,
        cache_write_1h: int = 0,
    ) -> Charge:
        """Price one response. Input tokens exclude all cache reads and writes."""
        prompt = input_tokens + cache_read + cache_write_5m + cache_write_1h
        rates = _MODELS.get(model)
        if model == "anthropic:claude-haiku-5-5" and prompt > 100_000:
            rates = _LONG_HAIKU
        usage = {
            "input": input_tokens,
            "output": output_tokens,
            "cache_read": cache_read,
            "cache_write_5m": cache_write_5m,
            "cache_write_1h": cache_write_1h,
        }
        override = self.models.get(model)
        if override is not None:
            rates = override
        prices = rates.model_dump() if rates else {}
        return Charge(
            model,
            tuple(
                LineItem(kind, count, prices.get(kind), 1_000_000)
                for kind, count in usage.items()
                if count or kind in {"input", "output"}
            ),
        )

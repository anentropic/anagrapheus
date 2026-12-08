"""
What a run cost, from its recorded token counts and a snapshot of OpenRouter's prices.

Usage replays exactly from the pins, so cost is computed, not recorded: the run's
config keeps the price snapshot taken when it started, and every report and replay
prices the same tokens the same way.
"""

from __future__ import annotations

import urllib.request
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel

if TYPE_CHECKING:
    from collections.abc import Iterable

    from pydantic_ai.usage import RunUsage

__all__ = ["Price", "Usage", "fetch_prices", "route_id"]

_MODELS_URL: Final = "https://openrouter.ai/api/v1/models"
_PREFIX: Final = "openrouter:"


class Price(BaseModel, frozen=True):
    """US dollars per token."""

    input: float
    output: float
    cache_read: float | None = None
    #: What writing a token to the cache costs (Anthropic: 1.25x input for 5 minutes).
    #: Snapshots from before it was kept price writes as plain input.
    cache_write: float | None = None


class Usage(BaseModel, frozen=True):
    """One model's share of a question: tokens, calls and dollars."""

    input_tokens: int = 0
    cache_read_tokens: int = 0
    #: Input tokens written to the cache (part of ``input_tokens``, like reads).
    cache_write_tokens: int = 0
    output_tokens: int = 0
    requests: int = 0
    tool_calls: int = 0
    cost_usd: float = 0.0

    @classmethod
    def of(cls, usage: RunUsage, price: Price | None) -> Usage:
        """Price ``usage``; cache reads and writes at their own rates where there are some."""
        cost = 0.0
        if price is not None:
            cached = usage.cache_read_tokens if price.cache_read is not None else 0
            written = usage.cache_write_tokens if price.cache_write is not None else 0
            cost = (
                (usage.input_tokens - cached - written) * price.input
                + cached * (price.cache_read or 0.0)
                + written * (price.cache_write or 0.0)
                + usage.output_tokens * price.output
            )
        return cls(
            input_tokens=usage.input_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            output_tokens=usage.output_tokens,
            requests=usage.requests,
            tool_calls=usage.tool_calls,
            cost_usd=cost,
        )


class _Pricing(BaseModel):
    prompt: float
    completion: float
    input_cache_read: float | None = None
    input_cache_write: float | None = None


class _Entry(BaseModel):
    id: str
    pricing: _Pricing


class _Listing(BaseModel):
    data: list[_Entry]


def route_id(model: str) -> str:
    """OpenRouter's id for a pydantic-ai model string: ``openrouter:a/b`` is ``a/b``."""
    return model.removeprefix(_PREFIX)


def fetch_prices(models: Iterable[str], *, batch: bool = False) -> dict[str, Price]:
    """
    Today's OpenRouter price for each of ``models`` (pydantic-ai model strings).

    With ``batch``, the price of each model's ``:batch`` variant, keyed by the plain model
    string all the same: a batched call is the same call, billed at the batch rate. A
    model with no batch variant has no batch price, and is an error.
    """
    suffix = ":batch" if batch else ""
    wanted = {route_id(model) + suffix: model for model in models if model.startswith(_PREFIX)}
    if not wanted:
        return {}
    with urllib.request.urlopen(_MODELS_URL, timeout=30) as response:  # noqa: S310 -- fixed https URL
        listing = _Listing.model_validate_json(response.read())
    prices = {
        wanted[entry.id]: Price(
            input=entry.pricing.prompt,
            output=entry.pricing.completion,
            cache_read=entry.pricing.input_cache_read,
            cache_write=entry.pricing.input_cache_write,
        )
        for entry in listing.data
        if entry.id in wanted
    }
    missing = set(wanted.values()) - set(prices)
    if missing:
        kind = "batch price" if batch else "price"
        raise ValueError(f"OpenRouter lists no {kind} for {sorted(missing)}")
    return prices

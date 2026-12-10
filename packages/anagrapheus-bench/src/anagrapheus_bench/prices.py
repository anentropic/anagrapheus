"""
What a run cost, from its recorded token counts and a snapshot of OpenRouter's prices.

Usage replays exactly from the pins, so cost is computed, not recorded: the run's
config keeps the price snapshot taken when it started, and every report and replay
prices the same tokens the same way.
"""

from __future__ import annotations

import urllib.request
from typing import TYPE_CHECKING, Final, cast

from pydantic import BaseModel

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from pydantic_ai.usage import RunUsage

__all__ = ["Price", "Usage", "fetch_prices", "fetch_route_prices", "pinned_tag", "route_id"]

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


class _Endpoint(BaseModel):
    tag: str
    pricing: _Pricing


class _EndpointList(BaseModel):
    endpoints: list[_Endpoint]


class _Endpoints(BaseModel):
    data: _EndpointList


def pinned_tag(settings: Mapping[str, object] | None) -> str | None:
    """
    The one endpoint ``settings`` pin a model to, or ``None`` if they leave routing open.

    Pinned means OpenRouter routing with a single ``only`` (or ``order``) entry and no
    fallbacks: then every call is served, and priced, by that endpoint. A tag can name a
    precision or a tier, such as ``deepinfra/fp8`` or ``google-ai-studio/flex``.
    """
    routing = (settings or {}).get("openrouter_provider")
    if not isinstance(routing, dict):
        return None
    pin = cast("dict[str, object]", routing)
    if pin.get("allow_fallbacks", True):
        return None
    chosen = pin.get("only") or pin.get("order")
    if isinstance(chosen, list) and len(cast("list[object]", chosen)) == 1:
        return str(cast("list[object]", chosen)[0])
    return None


def fetch_route_prices(
    models: Iterable[str], *, batch: bool = False, settings: Mapping[str, object] | None = None
) -> dict[str, Price]:
    """
    Today's price for each of ``models`` as a run with ``settings`` will be charged.

    A run pinned to one endpoint (see :func:`pinned_tag`) pays that endpoint's price, read
    from the model's endpoint list (its ``:batch`` list with ``batch``); otherwise the
    price is OpenRouter's listed one, as :func:`fetch_prices` gives it.
    """
    tag = pinned_tag(settings)
    wanted = [model for model in models if model.startswith(_PREFIX)]
    if tag is None:
        return fetch_prices(wanted, batch=batch)
    prices: dict[str, Price] = {}
    for model in wanted:
        variant = route_id(model) + (":batch" if batch else "")
        url = f"{_MODELS_URL}/{variant}/endpoints"
        with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 -- https URL
            listing = _Endpoints.model_validate_json(response.read())
        match = [e for e in listing.data.endpoints if e.tag == tag]
        if not match:
            tags = sorted(e.tag for e in listing.data.endpoints)
            raise ValueError(f"{variant} has no endpoint tagged {tag!r}; it has {tags}")
        pricing = match[0].pricing
        prices[model] = Price(
            input=pricing.prompt,
            output=pricing.completion,
            cache_read=pricing.input_cache_read,
            cache_write=pricing.input_cache_write,
        )
    return prices

"""Pricing a run as it will be charged: OpenRouter's listing, or one pinned endpoint."""

from __future__ import annotations

import io
import json
import urllib.request
from typing import TYPE_CHECKING

import pytest

from anagrapheus_bench.prices import fetch_route_prices, pinned_tag

if TYPE_CHECKING:
    from collections.abc import Iterator


def pin(*tags: str, fallbacks: bool = False) -> dict[str, object]:
    return {"openrouter_provider": {"only": list(tags), "allow_fallbacks": fallbacks}}


def test_only_a_single_endpoint_without_fallbacks_is_pinned() -> None:
    assert pinned_tag(pin("deepinfra/fp8")) == "deepinfra/fp8"
    assert pinned_tag({"openrouter_provider": {"order": ["openai"], "allow_fallbacks": False}}) == (
        "openai"
    )
    assert pinned_tag(pin("deepinfra/fp8", fallbacks=True)) is None
    assert pinned_tag({"openrouter_provider": {"only": ["openai"]}}) is None  # fallbacks default on
    assert pinned_tag(pin("openai", "azure")) is None
    assert pinned_tag({"max_tokens": 10}) is None
    assert pinned_tag(None) is None


@pytest.fixture
def endpoints(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    asked: list[str] = []
    listing = {
        "data": {
            "endpoints": [
                {
                    "tag": "deepinfra/fp8",
                    "pricing": {"prompt": "0.00000014", "completion": "0.00000042"},
                },
                {
                    "tag": "wafer/us",
                    "pricing": {"prompt": "0.00000005", "completion": "0.00000048"},
                },
            ]
        }
    }

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        asked.append(url)
        return io.BytesIO(json.dumps(listing).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    yield asked


def test_a_pinned_run_pays_its_endpoints_price(endpoints: list[str]) -> None:
    model = "openrouter:deepseek/deepseek-v4.1-flash"
    price = fetch_route_prices([model], batch=True, settings=pin("deepinfra/fp8"))[model]
    assert (price.input, price.output) == (1.4e-7, 4.2e-7)
    assert endpoints == [
        "https://openrouter.ai/api/v1/models/deepseek/deepseek-v4.1-flash:batch/endpoints"
    ]


def test_an_unknown_pin_is_an_error_naming_the_endpoints(endpoints: list[str]) -> None:
    with pytest.raises(ValueError, match="wafer/us"):
        fetch_route_prices(["openrouter:a/b"], settings=pin("nowhere/fp4"))

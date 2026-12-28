"""Tests for the SSE event generator and router factory."""

import asyncio
import json
from types import SimpleNamespace

from app.market import stream
from app.market.cache import PriceCache


class FakeRequest:
    client = SimpleNamespace(host="test")

    async def is_disconnected(self) -> bool:
        return False


def _events(cache: PriceCache):
    return stream._generate_events(cache, FakeRequest(), interval=0.01)


async def _next(gen) -> str:
    return await asyncio.wait_for(anext(gen), timeout=1)


async def test_retry_then_full_snapshot():
    cache = PriceCache()
    cache.update("AAPL", 190.0)
    gen = _events(cache)
    assert await _next(gen) == "retry: 1000\n\n"
    event = await _next(gen)
    assert event.startswith("data: ") and event.endswith("\n\n")
    assert json.loads(event[6:])["AAPL"]["price"] == 190.0
    await gen.aclose()


async def test_removing_the_last_ticker_sends_empty_snapshot():
    cache = PriceCache()
    cache.update("AAPL", 190.0)
    gen = _events(cache)
    await _next(gen)
    await _next(gen)
    cache.remove("AAPL")
    assert await _next(gen) == "data: {}\n\n"
    await gen.aclose()


async def test_heartbeat_when_nothing_changes(monkeypatch):
    monkeypatch.setattr(stream, "HEARTBEAT_SECONDS", 0.05)
    gen = _events(PriceCache())
    await _next(gen)
    await _next(gen)
    assert await _next(gen) == ": keep-alive\n\n"
    await gen.aclose()


def test_each_router_has_exactly_one_route():
    stream.create_stream_router(PriceCache())
    assert len(stream.create_stream_router(PriceCache()).routes) == 1

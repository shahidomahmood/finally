"""Ticker normalization, daily change, simulator determinism, and fallback."""

import pytest

from app.market import (
    MarketDataUnavailableError,
    PriceCache,
    normalize_ticker,
    start_market_data,
)
from app.market.massive_client import MassiveDataSource
from app.market.simulator import GBMSimulator, SimulatorDataSource


def test_normalize_ticker():
    assert normalize_ticker("  aapl ") == "AAPL"
    assert normalize_ticker("brk.b") == "BRK.B"
    for bad in ("", "TOOLONG", "AA PL", "123", "A;B"):
        with pytest.raises(ValueError):
            normalize_ticker(bad)


def test_reference_price_is_sticky_and_drives_day_change():
    cache = PriceCache()
    cache.update("AAPL", 100.0)
    cache.update("AAPL", 104.0)
    update = cache.update("AAPL", 105.0)
    assert update.previous_price == 104.0
    assert update.reference_price == 100.0
    assert update.day_change_percent == 5.0


def test_remove_bumps_version_once():
    cache = PriceCache()
    cache.update("AAPL", 100.0)
    version = cache.version
    cache.remove("AAPL")
    cache.remove("AAPL")
    assert cache.version == version + 1


def test_same_seed_same_path():
    a, b = (GBMSimulator(["AAPL", "V", "ZZZZ"], seed=42) for _ in range(2))
    assert [a.step() for _ in range(50)] == [b.step() for _ in range(50)]


def test_price_never_rounds_to_zero():
    sim = GBMSimulator(["AAPL"], seed=1)
    sim._prices["AAPL"] = 1e-9
    assert sim.step()["AAPL"] == 0.01


async def test_simulator_normalizes_and_does_not_retick_existing():
    cache = PriceCache()
    source = SimulatorDataSource(price_cache=cache, update_interval=60)
    await source.start(["aapl"])
    version = cache.version
    await source.add_ticker("AAPL ")
    assert source.get_tickers() == ["AAPL"]
    assert cache.version == version
    await source.stop()


async def test_rejected_massive_key_falls_back_to_simulator(monkeypatch):
    async def reject(self, tickers):
        raise MarketDataUnavailableError("NOT_AUTHORIZED")

    monkeypatch.setenv("MASSIVE_API_KEY", "k")
    monkeypatch.setattr(MassiveDataSource, "start", reject)
    cache = PriceCache()
    source = await start_market_data(cache, ["AAPL"])
    assert source.name == "simulator"
    assert cache.get_price("AAPL") is not None
    await source.stop()

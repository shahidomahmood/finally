"""Tests for MassiveDataSource: the real RESTClient against a local fake server.

Mocking the client's return values hides field-name and URL mistakes, so these
tests exercise the real request and the real deserialization.
"""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.market import massive_client
from app.market.cache import PriceCache
from app.market.interface import MarketDataUnavailableError
from app.market.massive_client import MassiveDataSource, _to_seconds

T = 1675190399  # Unix seconds


def wire_snapshot(ticker: str, **overrides) -> dict:
    """A snapshot as it appears on the wire (short keys, mixed ns/ms units)."""
    snap = {
        "ticker": ticker,
        "lastTrade": {"p": 125.07, "s": 100, "t": T * 10**9},
        "min": {"c": 125.05, "t": T * 10**3},
        "day": {"c": 125.0},
        "prevDay": {"c": 130.0},
        "updated": T * 10**9,
    }
    return {k: v for k, v in (snap | overrides).items() if v is not None}


@pytest.fixture
def server(monkeypatch):
    """Fake Massive API. Set .status / .tickers; read .paths."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            srv.paths.append(self.path)
            body = json.dumps({"status": "OK", "tickers": srv.tickers}).encode()
            self.send_response(srv.status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    srv.status, srv.tickers, srv.paths = 200, [], []
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    real_client = massive_client.RESTClient
    base = f"http://127.0.0.1:{srv.server_port}"
    monkeypatch.setattr(
        massive_client, "RESTClient", lambda **kwargs: real_client(base=base, **kwargs)
    )
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
async def source():
    src = MassiveDataSource(api_key="k", price_cache=PriceCache(), poll_interval=60.0)
    yield src
    await src.stop()


async def test_start_requests_correct_url_and_fills_cache(server, source):
    server.tickers = [wire_snapshot("AAPL")]
    await source.start(["aapl", "MSFT"])

    path = server.paths[0]
    assert path.startswith("/v2/snapshot/locale/us/markets/stocks/tickers?")
    assert "tickers=AAPL%2CMSFT" in path

    update = source._cache.get("AAPL")
    assert update.price == 125.07
    assert update.timestamp == T
    assert update.reference_price == 130.0
    assert update.day_change_percent == pytest.approx(-3.7923)


@pytest.mark.parametrize(
    ("overrides", "price"),
    [
        ({"lastTrade": None}, 125.05),
        ({"lastTrade": None, "min": {"c": 0, "t": 0}}, 125.0),
        ({"lastTrade": None, "min": None, "day": {"c": 0}}, 130.0),
    ],
)
async def test_price_fallback_order(server, source, overrides, price):
    server.tickers = [wire_snapshot("AAPL", **overrides)]
    await source.start(["AAPL"])
    assert source._cache.get_price("AAPL") == price
    assert source._cache.get("AAPL").timestamp == T


async def test_snapshot_without_price_is_skipped(server, source):
    server.tickers = [{"ticker": "BAD"}, wire_snapshot("AAPL")]
    await source.start(["BAD", "AAPL"])
    assert "BAD" not in source._cache
    assert "AAPL" in source._cache


@pytest.mark.parametrize("status", [401, 403])
async def test_rejected_key_raises_from_start(server, source, status):
    server.status = status
    with pytest.raises(MarketDataUnavailableError):
        await source.start(["AAPL"])


@pytest.mark.parametrize("status", [429, 500])
async def test_transient_error_is_not_raised_or_hammered(server, source, status):
    server.status = status
    await source.start(["AAPL"])
    assert len(server.paths) == 1  # No hidden client-side retries


async def test_rejection_while_running_does_not_kill_the_poller(server, source):
    source._interval = 0.02
    server.tickers = [wire_snapshot("AAPL")]
    await source.start(["AAPL"])
    server.status = 403
    await asyncio.sleep(0.1)
    server.status = 200
    server.tickers = [wire_snapshot("AAPL", lastTrade={"p": 99.0, "t": T * 10**9})]
    await asyncio.sleep(0.2)
    assert source._cache.get_price("AAPL") == 99.0


async def test_add_ticker_polls_immediately(server, source):
    await source.start(["AAPL"])
    server.tickers = [wire_snapshot("PYPL")]
    await source.add_ticker("pypl")
    await asyncio.sleep(0.2)  # Far less than the 60s poll interval
    assert source._cache.get_price("PYPL") == 125.07


async def test_ticker_removed_during_poll_stays_removed(server, source):
    server.tickers = [wire_snapshot("AAPL"), wire_snapshot("MSFT")]
    await source.start(["AAPL", "MSFT"])

    poll = asyncio.create_task(source._poll_once())
    await asyncio.sleep(0)  # The request is now in flight
    await source.remove_ticker("MSFT")
    await poll
    assert "MSFT" not in source._cache


def test_client_applies_its_timeout():
    source = MassiveDataSource(api_key="k", price_cache=PriceCache())
    client = source._create_client()
    pool = client.client.connection_from_url("https://api.massive.com")
    assert pool.timeout.read_timeout == 10.0


@pytest.mark.parametrize("raw", [T * 10**3, T * 10**6, T * 10**9])
def test_to_seconds(raw):
    assert _to_seconds(raw) == pytest.approx(T)


async def test_empty_watchlist_makes_no_request(server, source):
    await source.start([])
    assert server.paths == []


async def test_stop_is_idempotent(server, source):
    await source.start(["AAPL"])
    await source.stop()
    await source.stop()

"""Massive (Polygon.io) API client for real market data."""

from __future__ import annotations

import asyncio
import logging

from massive import RESTClient
from massive.exceptions import BadResponse
from massive.rest.models import TickerSnapshot

from .cache import PriceCache
from .interface import MarketDataSource, MarketDataUnavailableError
from .tickers import normalize_ticker, normalize_tickers

logger = logging.getLogger(__name__)


class MassiveDataSource(MarketDataSource):
    """MarketDataSource backed by the Massive (Polygon.io) REST API.

    Polls GET /v2/snapshot/locale/us/markets/stocks/tickers for all tracked
    tickers in a single API call, then writes results to the PriceCache.
    """

    name = "massive"

    def __init__(
        self,
        api_key: str,
        price_cache: PriceCache,
        poll_interval: float = 15.0,
    ) -> None:
        self._api_key = api_key
        self._cache = price_cache
        self._interval = poll_interval
        self._tickers: list[str] = []
        self._task: asyncio.Task | None = None
        self._client: RESTClient | None = None
        self._wake = asyncio.Event()  # Set by add_ticker() to poll early

    async def start(self, tickers: list[str]) -> None:
        self._client = self._create_client()
        self._tickers = normalize_tickers(tickers)

        # Immediate first poll: fills the cache, and proves that the key works
        try:
            await self._poll_once()
        except BadResponse as e:
            self._client = None
            raise MarketDataUnavailableError(f"Massive rejected the request: {e}") from e

        self._task = asyncio.create_task(self._poll_loop(), name="massive-poller")
        logger.info(
            "Massive poller started: %d tickers, %.1fs interval",
            len(self._tickers),
            self._interval,
        )

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        self._client = None
        logger.info("Massive poller stopped")

    async def add_ticker(self, ticker: str) -> None:
        ticker = normalize_ticker(ticker)
        if ticker not in self._tickers:
            self._tickers.append(ticker)
            self._wake.set()
            logger.info("Massive: added ticker %s", ticker)

    async def remove_ticker(self, ticker: str) -> None:
        ticker = normalize_ticker(ticker)
        self._tickers = [t for t in self._tickers if t != ticker]
        self._cache.remove(ticker)
        logger.info("Massive: removed ticker %s", ticker)

    def get_tickers(self) -> list[str]:
        return list(self._tickers)

    # --- Internal ---

    def _create_client(self) -> RESTClient:
        # retries=0: the poll loop is the retry. The client's default of 3 would
        # turn one 429 into four requests against the same rate limit.
        client = RESTClient(api_key=self._api_key, retries=0)
        # massive 2.2.0 builds a Timeout but never applies it, so a stalled
        # connection would hang the poller forever. Apply it to the pool.
        client.client.connection_pool_kw["timeout"] = client.timeout
        return client

    async def _poll_loop(self) -> None:
        """Poll on interval, or sooner when a ticker is added."""
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._interval)
            except TimeoutError:
                pass
            self._wake.clear()

            try:
                await self._poll_once()
            except BadResponse as e:
                logger.error("Massive rejected the request: %s", e)

    async def _poll_once(self) -> None:
        """Execute one poll cycle: fetch snapshots, update cache.

        BadResponse (non-retryable 4xx: bad key, no entitlement) propagates.
        Everything else (429, 5xx, network) is logged; the next cycle retries.
        """
        if not self._tickers or not self._client:
            return

        try:
            # RESTClient is synchronous: run it in a thread, off the event loop.
            snapshots = await asyncio.to_thread(self._fetch_snapshots, list(self._tickers))
        except BadResponse:
            raise
        except Exception as e:
            logger.warning("Massive poll failed, will retry: %s", e)
            return

        for snap in snapshots:
            # A ticker removed while the request was in flight must stay removed
            if snap.ticker not in self._tickers:
                continue
            quote = _extract_quote(snap)
            if quote is None:
                logger.warning("No usable price in snapshot for %s", snap.ticker)
                continue
            price, timestamp = quote
            self._cache.update(
                ticker=snap.ticker,
                price=price,
                timestamp=timestamp,
                reference_price=_positive(snap.prev_day and snap.prev_day.close),
            )

    def _fetch_snapshots(self, tickers: list[str]) -> list[TickerSnapshot]:
        """Synchronous call to the Massive REST API. Runs in a thread."""
        # Pass the plain string. The SnapshotMarketType enum formats into the URL
        # as "SnapshotMarketType.STOCKS" and also selects the wrong locale.
        return self._client.get_snapshot_all(market_type="stocks", tickers=tickers)


def _extract_quote(snap: TickerSnapshot) -> tuple[float, float | None] | None:
    """Best available (price, unix_seconds), or None if there is no usable price.

    last_trade is only present on plans that include trades, and today's bars are
    empty between the overnight reset and the first trade, so fall back in order.
    """
    candidates = [
        (
            snap.last_trade and snap.last_trade.price,
            snap.last_trade and snap.last_trade.sip_timestamp,
        ),
        (snap.min and snap.min.close, snap.min and snap.min.timestamp),
        (snap.day and snap.day.close, snap.updated),
        (snap.prev_day and snap.prev_day.close, snap.updated),
    ]
    for price, timestamp in candidates:
        if _positive(price):
            return price, _to_seconds(timestamp)
    return None


def _positive(value: float | None) -> float | None:
    return value if value and value > 0 else None


def _to_seconds(timestamp: int | None) -> float | None:
    """Convert a ns / us / ms Unix timestamp to seconds.

    Trades and `updated` are in nanoseconds but minute bars are in milliseconds.
    Seconds stay below 1e11 until the year 5138, so magnitude is unambiguous.
    """
    if not timestamp:
        return None
    seconds = float(timestamp)
    while seconds > 1e11:
        seconds /= 1000
    return seconds

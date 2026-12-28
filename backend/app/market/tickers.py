"""Ticker normalization shared by routes, the LLM action handler, and data sources."""

from __future__ import annotations

import re

# 1-5 letters with an optional share-class suffix, e.g. AAPL, V, BRK.B
_TICKER_RE = re.compile(r"[A-Z]{1,5}(\.[A-Z]{1,2})?")


def normalize_ticker(raw: str) -> str:
    """Return the canonical (trimmed, upper-case) ticker, or raise ValueError."""
    ticker = raw.strip().upper()
    if not _TICKER_RE.fullmatch(ticker):
        raise ValueError(f"Invalid ticker symbol: {raw!r}")
    return ticker


def normalize_tickers(raw: list[str]) -> list[str]:
    """Normalize a list, dropping duplicates while preserving order."""
    return list(dict.fromkeys(normalize_ticker(t) for t in raw))

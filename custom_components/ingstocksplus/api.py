"""ING component-api and optional Yahoo Finance fallback helpers."""

from __future__ import annotations

import logging
import re
import time
from typing import Any
from urllib.parse import quote

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    API_FALLBACK_HEADER_URLS,
    API_HEADER_URL,
    API_KEYFIGURES_FALLBACK_URL,
    API_KEYFIGURES_URL,
    API_TIMEOUT,
    DATA_YAHOO_CACHE,
    DOMAIN,
    ING_API_HEADERS,
    YAHOO_SYMBOL_CACHE_TTL_SEC,
)

_LOGGER = logging.getLogger(__name__)

ISIN_PATTERN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
YAHOO_SEARCH_URL = "https://query1.finance.yahoo.com/v1/finance/search"
# v7/v10 quote endpoints often require crumbs (401); chart+events stays open
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart"
YAHOO_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json",
}

# Alias kept for tests
YAHOO_SYMBOL_CACHE_KEY = DATA_YAHOO_CACHE
_CACHE_MISS = object()


class INGApiError(Exception):
    """Raised when the ING API request fails."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def normalize_isin(value: str) -> str:
    """Normalize and validate ISIN format (ISO 6166)."""
    isin = value.strip().upper()
    if not ISIN_PATTERN.match(isin):
        raise ValueError("invalid_isin")
    return isin


def _client_timeout() -> aiohttp.ClientTimeout:
    return aiohttp.ClientTimeout(total=API_TIMEOUT)


def _session(hass: HomeAssistant) -> aiohttp.ClientSession:
    return async_get_clientsession(hass)


def normalize_header_payload(payload: Any) -> dict[str, Any] | None:
    """Normalize ING instrument-header / instrumentheader payload to a single dict."""
    if isinstance(payload, list):
        if not payload:
            return None
        first = payload[0]
        return first if isinstance(first, dict) else None

    if isinstance(payload, dict):
        for list_key in ("items", "instruments", "results", "data"):
            nested_list = payload.get(list_key)
            if isinstance(nested_list, list) and nested_list:
                first = nested_list[0]
                if isinstance(first, dict):
                    return first
        return payload

    return None


def extract_price(payload: dict[str, Any]) -> Any:
    """Extract price across ING instrument-header / fund / ETF / share payloads."""
    for key in ("price", "lastPrice", "nav", "issuePrice", "currentPrice", "bidPrice"):
        if payload.get(key) is not None:
            return payload.get(key)
    for nested_key in ("quote", "prices", "instrument", "header"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            for key in ("price", "lastPrice", "nav", "currentPrice"):
                if nested.get(key) is not None:
                    return nested.get(key)
    return None


def extract_currency(payload: dict[str, Any]) -> str:
    """Extract currency sign/symbol across ING payloads."""
    for key in ("currencySign", "currency", "currencyIsoCode"):
        val = payload.get(key)
        if val:
            return str(val)
    for nested_key in ("quote", "instrument"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            for key in ("currencySign", "currency", "currencyIsoCode"):
                if nested.get(key):
                    return str(nested.get(key))
    return "€"


async def _fetch_json(
    session: aiohttp.ClientSession,
    url: str,
    *,
    allow_404: bool = False,
) -> Any:
    """Perform an HTTP GET against the ING API and decode JSON."""
    try:
        async with session.get(
            url, headers=ING_API_HEADERS, timeout=_client_timeout()
        ) as resp:
            if resp.status == 404 and allow_404:
                _LOGGER.debug("Endpoint returned 404: %s", url)
                return None
            if resp.status != 200:
                raise INGApiError(
                    f"HTTP {resp.status} for {url}",
                    status=resp.status,
                )
            return await resp.json(content_type=None)
    except INGApiError:
        raise
    except TimeoutError as err:
        raise INGApiError(f"Timeout fetching {url}") from err
    except (aiohttp.ClientError, OSError) as err:
        raise INGApiError(f"Connection error fetching {url}: {err}") from err


async def async_fetch_instrument_header(
    hass: HomeAssistant,
    isin: str,
) -> dict[str, Any]:
    """Fetch instrument header with primary + legacy fallback endpoints.

    Raises INGApiError when no candidate returns a usable price payload.
    """
    encoded = quote(isin)
    candidate_urls = [API_HEADER_URL.format(isin=encoded)] + [
        tmpl.format(isin=encoded) for tmpl in API_FALLBACK_HEADER_URLS
    ]
    session = _session(hass)
    last_err: INGApiError | None = None

    for idx, url in enumerate(candidate_urls):
        try:
            raw = await _fetch_json(session, url, allow_404=False)
        except INGApiError as err:
            last_err = err
            if idx < len(candidate_urls) - 1:
                _LOGGER.debug(
                    "Endpoint failed for %s at %s (%s), trying next",
                    isin,
                    url,
                    err,
                )
                continue
            raise

        data = normalize_header_payload(raw)
        if isinstance(data, dict) and extract_price(data) is not None:
            if idx > 0:
                _LOGGER.debug("Resolved %s via fallback endpoint %s", isin, url)
            return data

        last_err = INGApiError("No price in instrumentheader")
        if idx < len(candidate_urls) - 1:
            _LOGGER.debug(
                "No usable price for %s at %s, trying next",
                isin,
                url,
            )
            continue

    if last_err is not None:
        raise last_err
    raise INGApiError(f"instrument-header failed for {isin}")


async def async_fetch_keyfigures(
    hass: HomeAssistant,
    isin: str,
) -> tuple[dict[str, Any], bool]:
    """Fetch keyfigures. Soft-fails: returns ({}, False) on any non-success.

    Tries share-ng first, then the legacy share/keyfigures path.
    """
    encoded = quote(isin)
    candidate_urls = [
        API_KEYFIGURES_URL.format(isin=encoded),
        API_KEYFIGURES_FALLBACK_URL.format(isin=encoded),
    ]
    session = _session(hass)

    for idx, url in enumerate(candidate_urls):
        try:
            data = await _fetch_json(session, url, allow_404=True)
        except INGApiError as err:
            _LOGGER.debug(
                "Keyfigures endpoint failed for %s at %s: %s",
                isin,
                url,
                err,
            )
            if idx < len(candidate_urls) - 1:
                continue
            _LOGGER.warning(
                "Keyfigures fetch failed for %s: %s; continuing with price only.",
                isin,
                err,
            )
            return {}, False

        if isinstance(data, dict) and data:
            if idx > 0:
                _LOGGER.debug(
                    "Resolved keyfigures for %s via fallback endpoint %s",
                    isin,
                    url,
                )
            return data, True

        if idx < len(candidate_urls) - 1:
            _LOGGER.debug(
                "No keyfigures for %s at %s, trying fallback",
                isin,
                url,
            )
            continue

    _LOGGER.debug("No keyfigures for %s (all endpoints empty/404).", isin)
    return {}, False


def map_instrument_data(
    isin: str,
    header: dict[str, Any],
    keyfigures: dict[str, Any],
    keyfigures_available: bool,
    *,
    keyfigures_source: str = "ing",
) -> dict[str, Any]:
    """Normalize ING API payloads into coordinator data."""
    change_percent = (
        header.get("changePercent")
        if header.get("changePercent") is not None
        else header.get("performancePercent")
    )
    change_absolute = (
        header.get("changeAbsolute")
        if header.get("changeAbsolute") is not None
        else header.get("performanceAbsolute")
    )
    last_update = (
        header.get("priceChangeDate")
        or header.get("lastUpdate")
        or header.get("date")
        or header.get("navDate")
    )
    return {
        "name": header.get("name")
        or header.get("title")
        or header.get("instrumentName"),
        "isin": header.get("isin") or isin,
        "currency": extract_currency(header),
        "change_percent": change_percent,
        "change_absolute": change_absolute,
        "exchange": header.get("exchangeName") or header.get("marketName"),
        "last_update": last_update,
        "price": extract_price(header),
        "keyfigures_available": bool(keyfigures_available),
        "keyfigures_source": keyfigures_source,
        "dividend_yield": keyfigures.get("dividendYield"),
        "dividend_per_share": keyfigures.get("dividendPerShare"),
        "price_earnings_ratio": keyfigures.get("priceEarningsRatio"),
        "market_capitalization": keyfigures.get("marketCapitalization"),
        "market_cap_currency": keyfigures.get("marketCapitalizationCurrencyIsoCode"),
        "52w_low": keyfigures.get("fiftyTwoWeekLow"),
        "52w_high": keyfigures.get("fiftyTwoWeekHigh"),
    }


def _safe_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _yahoo_symbol_cache(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    domain_data = hass.data.setdefault(DOMAIN, {})
    cache = domain_data.get(YAHOO_SYMBOL_CACHE_KEY)
    if not isinstance(cache, dict):
        cache = {}
        domain_data[YAHOO_SYMBOL_CACHE_KEY] = cache
    return cache


def _cache_get_yahoo_symbol(hass: HomeAssistant, isin: str) -> Any:
    """Return cached symbol, None (cached empty), or _CACHE_MISS if absent/expired."""
    entry = _yahoo_symbol_cache(hass).get(isin.upper())
    if not isinstance(entry, dict):
        return _CACHE_MISS
    expires = entry.get("expires")
    if not isinstance(expires, (int, float)) or expires <= time.time():
        return _CACHE_MISS
    symbol = entry.get("symbol")
    return str(symbol) if symbol else None


def _cache_set_yahoo_symbol(
    hass: HomeAssistant,
    isin: str,
    symbol: str | None,
    *,
    ttl_sec: int = YAHOO_SYMBOL_CACHE_TTL_SEC,
) -> None:
    _yahoo_symbol_cache(hass)[isin.upper()] = {
        "symbol": symbol,
        "expires": time.time() + ttl_sec,
    }


async def async_resolve_yahoo_symbol(
    hass: HomeAssistant,
    isin: str,
    *,
    use_cache: bool = True,
) -> str | None:
    """Resolve ISIN to a Yahoo Finance symbol via unofficial search.

    Results (including negative lookups) are cached in hass.data for
    YAHOO_SYMBOL_CACHE_TTL_SEC to reduce search traffic and rate limits.
    """
    if use_cache:
        cached = _cache_get_yahoo_symbol(hass, isin)
        if cached is not _CACHE_MISS:
            return cached

    session = _session(hass)
    url = f"{YAHOO_SEARCH_URL}?q={quote(isin)}&quotesCount=5&newsCount=0"
    symbol: str | None = None
    try:
        async with session.get(
            url, headers=YAHOO_HEADERS, timeout=_client_timeout()
        ) as resp:
            if resp.status != 200:
                _LOGGER.debug("Yahoo search HTTP %s for %s", resp.status, isin)
                if use_cache:
                    # Do not cache hard failures long; short negative avoid hammering
                    _cache_set_yahoo_symbol(hass, isin, None, ttl_sec=300)
                return None
            payload = await resp.json()
    except (aiohttp.ClientError, TimeoutError, OSError) as err:
        _LOGGER.debug("Yahoo search failed for %s: %s", isin, err)
        return None

    quotes = payload.get("quotes") if isinstance(payload, dict) else None
    if isinstance(quotes, list):
        isin_upper = isin.upper()
        for quote_item in quotes:
            if not isinstance(quote_item, dict):
                continue
            candidate = quote_item.get("symbol")
            if not candidate:
                continue
            if str(quote_item.get("isin") or "").upper() == isin_upper:
                symbol = str(candidate)
                break
            # Prefer equity/ETF quotes when ISIN field is absent
            quote_type = str(quote_item.get("quoteType") or "").upper()
            if quote_type in {"EQUITY", "ETF", "MUTUALFUND"}:
                symbol = str(candidate)
                break

        if symbol is None:
            for quote_item in quotes:
                if isinstance(quote_item, dict) and quote_item.get("symbol"):
                    symbol = str(quote_item["symbol"])
                    break

    if use_cache:
        _cache_set_yahoo_symbol(hass, isin, symbol)
    return symbol


async def async_fetch_yahoo_keyfigures(
    hass: HomeAssistant,
    isin: str,
) -> dict[str, Any]:
    """Fetch dividend fields from Yahoo chart events. Soft-fails to {}.

    P/E is typically provided by ING for equities; Yahoo quote APIs often require
    auth crumbs, so this fallback focuses on dividends via the open chart API.
    """
    symbol = await async_resolve_yahoo_symbol(hass, isin)
    if not symbol:
        return {}

    session = _session(hass)
    url = (
        f"{YAHOO_CHART_URL}/{quote(symbol)}"
        f"?range=1y&interval=1mo&events=div%7Csplit"
    )
    try:
        async with session.get(
            url, headers=YAHOO_HEADERS, timeout=_client_timeout()
        ) as resp:
            if resp.status != 200:
                _LOGGER.debug(
                    "Yahoo chart HTTP %s for %s (%s)", resp.status, isin, symbol
                )
                return {}
            payload = await resp.json()
    except (aiohttp.ClientError, TimeoutError, OSError) as err:
        _LOGGER.debug("Yahoo chart failed for %s (%s): %s", isin, symbol, err)
        return {}

    chart = payload.get("chart", {}) if isinstance(payload, dict) else {}
    result = chart.get("result")
    if not isinstance(result, list) or not result or not isinstance(result[0], dict):
        return {}

    item = result[0]
    meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
    events = item.get("events") if isinstance(item.get("events"), dict) else {}
    dividends = events.get("dividends") if isinstance(events.get("dividends"), dict) else {}

    out: dict[str, Any] = {"yahoo_symbol": symbol}

    if dividends:
        ordered = sorted(
            (d for d in dividends.values() if isinstance(d, dict)),
            key=lambda d: int(d.get("date") or 0),
        )
        last_four = ordered[-4:]
        annual = 0.0
        for div in last_four:
            amount = _safe_float(div.get("amount"))
            if amount is not None:
                annual += amount
        if annual > 0:
            out["dividendPerShare"] = round(annual, 4)
            price = _safe_float(meta.get("regularMarketPrice"))
            if price and price > 0:
                out["dividendYield"] = round((annual / price) * 100, 4)

    return out


def merge_keyfigures_with_yahoo(
    mapped: dict[str, Any],
    yahoo: dict[str, Any],
) -> dict[str, Any]:
    """Fill missing dividend/PE fields from Yahoo; set keyfigures_source."""
    if not yahoo:
        if mapped.get("keyfigures_source") is None:
            mapped["keyfigures_source"] = "ing"
        return mapped

    filled = False
    ing_had = bool(mapped.get("keyfigures_available"))

    for mapped_key, yahoo_key in (
        ("dividend_per_share", "dividendPerShare"),
        ("dividend_yield", "dividendYield"),
        ("price_earnings_ratio", "priceEarningsRatio"),
    ):
        if mapped.get(mapped_key) is None and yahoo.get(yahoo_key) is not None:
            mapped[mapped_key] = yahoo[yahoo_key]
            filled = True

    if yahoo.get("yahoo_symbol"):
        mapped["yahoo_symbol"] = yahoo["yahoo_symbol"]

    if filled and ing_had:
        mapped["keyfigures_source"] = "mixed"
        mapped["keyfigures_available"] = True
    elif filled:
        mapped["keyfigures_source"] = "yahoo"
        mapped["keyfigures_available"] = True
    else:
        mapped["keyfigures_source"] = "ing" if ing_had else mapped.get(
            "keyfigures_source", "ing"
        )

    return mapped

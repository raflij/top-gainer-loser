"""Public Binance USDⓈ-M market data fetcher with isolated analyzer client context."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import logging
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import main
from analyzer.report_parser import ParsedMarketReport, ParsedReportEntry
from analyzer.settings import (
    AnalyzerSecretRedactor,
    AnalyzerSettings,
    sanitize_analyzer_exception,
)

BTC_BASELINE_SYMBOL = "BTCUSDT"
KLINE_INTERVALS: Tuple[str, ...] = ("1m", "5m", "15m", "1h")
EXCHANGE_INFO_CACHE_TTL_SECONDS = 15 * 60
MAX_MARKET_DATA_WORKERS = 5

PREMIUM_INDEX_ENDPOINT = "/fapi/v1/premiumIndex"
BOOK_TICKER_ENDPOINT = "/fapi/v1/ticker/bookTicker"
KLINES_ENDPOINT = "/fapi/v1/klines"
DEPTH_ENDPOINT = "/fapi/v1/depth"
AGG_TRADES_ENDPOINT = "/fapi/v1/aggTrades"
MARK_PRICE_KLINES_ENDPOINT = "/fapi/v1/markPriceKlines"

AGG_TRADES_PAGE_LIMIT = 1000
AGG_TRADES_MAX_PAGES = 5
MARK_PRICE_KLINE_INTERVAL = "1m"
MARK_PRICE_KLINE_MS = 60_000
RPI_EXCLUDED_DEPTH_NOTE = (
    "Binance depth excludes RPI orders; treat visible book as indicative only."
)


class MarketDataError(Exception):
    """Base error for analyzer market data operations."""

    def __init__(self, reason: str, detail: str = "") -> None:
        message = f"{reason}: {detail}" if detail else reason
        super().__init__(message)
        self.reason = reason
        self.detail = detail


class MarketDataFatalError(MarketDataError):
    """Fatal market data error that aborts the current analysis."""


class MarketDataHaltError(MarketDataFatalError):
    """Raised immediately on HTTP 418 from Binance."""


class _SymbolFetchError(MarketDataError):
    """Non-fatal per-symbol error that invalidates only that symbol."""


@dataclass
class _AnalyzerClientState:
    """In-memory state object compatible with main.BinanceClient."""

    next_fetch_not_before_utc: Optional[datetime] = None
    binance_418_halt: bool = False
    blocked_at_utc: Optional[datetime] = None
    blocked_until_utc: Optional[datetime] = None


class _InMemoryBinanceStateStore:
    """Isolated per-request state store so main.BinanceClient never mutates state.json."""

    def __init__(self) -> None:
        self._state = _AnalyzerClientState()

    @property
    def state(self) -> _AnalyzerClientState:
        return self._state

    def replace(self, **changes: Any) -> _AnalyzerClientState:
        for key, value in changes.items():
            setattr(self._state, key, value)
        return self._state


@dataclass(frozen=True)
class EndpointTrace:
    """Per-response timing and exchange timestamp metadata."""

    endpoint: str
    symbol: Optional[str]
    request_started_utc: datetime
    request_ended_utc: datetime
    received_monotonic: float
    exchange_time_ms: Optional[int]
    usage_header: Optional[str] = None
    usage_value: Optional[str] = None


@dataclass(frozen=True)
class SymbolFilters:
    """Validated Binance USDⓈ-M exchange filters for one symbol."""

    symbol: str
    tick_size: Decimal
    step_size: Decimal
    min_qty: Decimal
    max_qty: Decimal
    min_notional: Decimal


@dataclass(frozen=True)
class KlineCandle:
    """Normalized Binance kline candle."""

    open_time_ms: int
    close_time_ms: int
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    close_price: Decimal
    volume: Decimal
    quote_volume: Decimal
    is_closed: bool


@dataclass(frozen=True)
class IntervalKlines:
    """Completed and provisional klines for one interval."""

    interval: str
    closed_candles: Tuple[KlineCandle, ...]
    provisional_candle: Optional[KlineCandle]
    trace: EndpointTrace


@dataclass(frozen=True)
class SymbolMarketSnapshot:
    """Non-atomic public market snapshot for one validated symbol."""

    symbol: str
    filters: SymbolFilters
    last_price: Decimal
    price_change_percent: Decimal
    quote_volume_24h: Decimal
    mark_price: Decimal
    funding_rate: Decimal
    best_bid_price: Decimal
    best_bid_qty: Decimal
    best_ask_price: Decimal
    best_ask_qty: Decimal
    klines: Dict[str, IntervalKlines]
    traces: Tuple[EndpointTrace, ...]


@dataclass(frozen=True)
class InvalidSymbolReport:
    """Reason a report symbol was excluded during market data validation."""

    symbol: str
    group: str
    reason: str


@dataclass(frozen=True)
class InitialMarketDataBundle:
    """Complete initial market data snapshot for an analysis run."""

    server_time_ms: int
    server_time_received_monotonic: float
    server_time_trace: EndpointTrace
    exchange_info_trace: EndpointTrace
    btc_context: SymbolMarketSnapshot
    strongest: Tuple[SymbolMarketSnapshot, ...]
    weakest: Tuple[SymbolMarketSnapshot, ...]
    invalid_symbols: Tuple[InvalidSymbolReport, ...]


class ExchangeInfoCache:
    """Thread-safe TTL cache for /fapi/v1/exchangeInfo."""

    def __init__(self, ttl_seconds: float = EXCHANGE_INFO_CACHE_TTL_SECONDS) -> None:
        self._ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._cached_at_monotonic: Optional[float] = None
        self._filters_by_symbol: Optional[Dict[str, SymbolFilters]] = None
        self._cached_trace: Optional[EndpointTrace] = None

    def get_valid(
        self, now_monotonic: float
    ) -> Optional[Tuple[Dict[str, SymbolFilters], EndpointTrace]]:
        with self._lock:
            if (
                self._filters_by_symbol is None
                or self._cached_at_monotonic is None
                or self._cached_trace is None
            ):
                return None
            if (now_monotonic - self._cached_at_monotonic) >= self._ttl_seconds:
                return None
            return self._filters_by_symbol, self._cached_trace

    def set(
        self,
        filters_by_symbol: Dict[str, SymbolFilters],
        trace: EndpointTrace,
        now_monotonic: float,
    ) -> None:
        with self._lock:
            self._filters_by_symbol = filters_by_symbol
            self._cached_trace = trace
            self._cached_at_monotonic = now_monotonic

    def clear(self) -> None:
        with self._lock:
            self._filters_by_symbol = None
            self._cached_trace = None
            self._cached_at_monotonic = None


def _parse_strict_decimal(
    value: Any,
    field_name: str,
    *,
    positive: bool = False,
    non_negative: bool = False,
) -> Decimal:
    if isinstance(value, (bool, float)):
        raise ValueError(f"{field_name}_invalid_type")
    if isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{field_name}_empty")
        try:
            number = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"{field_name}_malformed") from exc
    else:
        raise ValueError(f"{field_name}_missing")
    if not number.is_finite():
        raise ValueError(f"{field_name}_non_finite")
    if positive and number <= 0:
        raise ValueError(f"{field_name}_not_positive")
    if non_negative and number < 0:
        raise ValueError(f"{field_name}_negative")
    return number


def _parse_optional_int_ms(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


def parse_exchange_info_filters(payload: Any) -> Dict[str, SymbolFilters]:
    """Parse /fapi/v1/exchangeInfo into validated USDT perpetual SymbolFilters."""
    if not isinstance(payload, dict):
        raise MarketDataFatalError("exchange_info_invalid_payload")
    symbols = payload.get("symbols")
    if not isinstance(symbols, list) or not symbols:
        raise MarketDataFatalError("exchange_info_missing_symbols")

    result: Dict[str, SymbolFilters] = {}
    for entry in symbols:
        if not isinstance(entry, dict):
            continue
        symbol = entry.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            continue
        if (
            entry.get("status") != "TRADING"
            or entry.get("contractType") != "PERPETUAL"
            or entry.get("quoteAsset") != "USDT"
            or entry.get("marginAsset") != "USDT"
        ):
            continue

        filters = entry.get("filters")
        if not isinstance(filters, list):
            continue

        by_type: Dict[str, List[Dict[str, Any]]] = {}
        for item in filters:
            if isinstance(item, dict) and isinstance(item.get("filterType"), str):
                by_type.setdefault(item["filterType"], []).append(item)

        price_filters = by_type.get("PRICE_FILTER", [])
        lot_filters = by_type.get("LOT_SIZE", [])
        min_notional_filters = by_type.get("MIN_NOTIONAL", [])
        if (
            len(price_filters) != 1
            or len(lot_filters) != 1
            or len(min_notional_filters) != 1
        ):
            continue

        try:
            tick_size = _parse_strict_decimal(
                price_filters[0].get("tickSize"), "tickSize", positive=True
            )
            step_size = _parse_strict_decimal(
                lot_filters[0].get("stepSize"), "stepSize", positive=True
            )
            min_qty = _parse_strict_decimal(
                lot_filters[0].get("minQty"), "minQty", positive=True
            )
            max_qty = _parse_strict_decimal(
                lot_filters[0].get("maxQty"), "maxQty", positive=True
            )
            min_notional = _parse_strict_decimal(
                min_notional_filters[0].get("notional"), "notional", positive=True
            )
        except ValueError:
            continue

        if min_qty > max_qty:
            continue

        result[symbol] = SymbolFilters(
            symbol=symbol,
            tick_size=tick_size,
            step_size=step_size,
            min_qty=min_qty,
            max_qty=max_qty,
            min_notional=min_notional,
        )

    return result


class AnalyzerBinanceTransport:
    """Thread-safe wrapper around main.BinanceClient with isolated per-request state."""

    def __init__(
        self,
        settings: AnalyzerSettings,
        *,
        session: Any = None,
        monotonic: Optional[Callable[[], float]] = None,
        utc_now: Optional[Callable[[], datetime]] = None,
        sleep: Optional[Callable[[float], None]] = None,
        redactor: Optional[AnalyzerSecretRedactor] = None,
        events: Optional[main.MonitorLogger] = None,
    ) -> None:
        self._settings = settings
        self._session = session
        self._monotonic = time.monotonic if monotonic is None else monotonic
        self._utc_now = (
            (lambda: datetime.now(timezone.utc)) if utc_now is None else utc_now
        )
        self._sleep = time.sleep if sleep is None else sleep
        self._redactor = redactor or AnalyzerSecretRedactor()
        if events is not None:
            self._events = events
        else:
            self._events = main.MonitorLogger(
                logging.getLogger("analyzer.market_data"),
                self._redactor,  # type: ignore[arg-type]
            )
        self._state_lock = threading.Lock()
        self._halted = False
        self._rate_limit_until_monotonic: Optional[float] = None

    @property
    def monotonic(self) -> Callable[[], float]:
        return self._monotonic

    @property
    def utc_now(self) -> Callable[[], datetime]:
        return self._utc_now

    def _build_client(self, timeout_seconds: float) -> main.BinanceClient:
        try:
            client_settings = SimpleNamespace(request_timeout_seconds=timeout_seconds)
            client = main.BinanceClient(
                settings=client_settings,  # type: ignore[arg-type]
                store=_InMemoryBinanceStateStore(),  # type: ignore[arg-type]
                events=self._events,
                session=self._session,
                monotonic=self._monotonic,
                utc_now=self._utc_now,
                sleep=self._sleep,
            )
            client.begin_round()
            return client
        except Exception as exc:
            raise MarketDataFatalError(
                "shared_client_init_failed",
                sanitize_analyzer_exception(exc, self._redactor),
            ) from exc

    def _check_halt_and_wait(self, deadline_monotonic: float) -> float:
        with self._state_lock:
            if self._halted:
                raise MarketDataHaltError("binance_418_halt")
            wait_until = self._rate_limit_until_monotonic

        now = self._monotonic()
        if wait_until is not None and wait_until > now:
            remaining = deadline_monotonic - now
            wait_seconds = wait_until - now
            if wait_seconds >= remaining:
                raise MarketDataFatalError(
                    "rate_limit_exceeds_deadline",
                    f"retry_after={wait_seconds:.1f}s",
                )
            self._sleep(wait_seconds)
            with self._state_lock:
                if self._halted:
                    raise MarketDataHaltError("binance_418_halt")

        remaining = deadline_monotonic - self._monotonic()
        if remaining <= 0:
            raise MarketDataFatalError("analysis_deadline_exceeded")
        return min(float(self._settings.market_data_timeout_seconds), remaining)

    def get_json(
        self,
        endpoint: str,
        *,
        deadline_monotonic: float,
        params: Optional[Dict[str, Any]] = None,
        symbol: Optional[str] = None,
    ) -> Tuple[main.BinanceResponse, EndpointTrace]:
        """Execute one public GET request via main.BinanceClient with 429/418 handling."""
        for attempt in range(2):
            effective_timeout = self._check_halt_and_wait(deadline_monotonic)
            client = self._build_client(effective_timeout)
            started_utc = self._utc_now()
            try:
                response = client.get(endpoint, params=params)
                ended_utc = self._utc_now()
                exchange_ms = _extract_exchange_time_ms(endpoint, response.payload)
                trace = EndpointTrace(
                    endpoint=endpoint,
                    symbol=symbol,
                    request_started_utc=started_utc,
                    request_ended_utc=ended_utc,
                    received_monotonic=response.received_monotonic,
                    exchange_time_ms=exchange_ms,
                    usage_header=response.usage_header,
                    usage_value=response.usage_value,
                )
                return response, trace
            except main.BinanceHalt as exc:
                with self._state_lock:
                    self._halted = True
                raise MarketDataHaltError("binance_418_halt") from exc
            except main.BinanceRateLimited as exc:
                retry_after = exc.retry_after
                if attempt == 0 and retry_after is not None and retry_after > 0:
                    now = self._monotonic()
                    remaining = deadline_monotonic - now
                    if retry_after < remaining:
                        with self._state_lock:
                            target = now + retry_after
                            if (
                                self._rate_limit_until_monotonic is None
                                or target > self._rate_limit_until_monotonic
                            ):
                                self._rate_limit_until_monotonic = target
                        continue
                raise MarketDataFatalError(
                    "binance_rate_limited",
                    f"endpoint={endpoint} retry_after={retry_after}",
                ) from exc
            except main.BinanceRequestError as exc:
                raise MarketDataError(
                    exc.reason,
                    sanitize_analyzer_exception(exc, self._redactor),
                ) from exc

        raise MarketDataFatalError("binance_rate_limited", f"endpoint={endpoint}")


def _extract_exchange_time_ms(endpoint: str, payload: Any) -> Optional[int]:
    if isinstance(payload, dict):
        for key in ("serverTime", "time", "closeTime", "T", "E"):
            val = _parse_optional_int_ms(payload.get(key))
            if val is not None:
                return val
    return None


def _parse_24h_ticker(
    payload: Any, expected_symbol: str
) -> Tuple[Decimal, Decimal, Decimal]:
    if not isinstance(payload, dict):
        raise _SymbolFetchError("ticker_invalid_payload")
    if payload.get("symbol") != expected_symbol:
        raise _SymbolFetchError("ticker_symbol_mismatch")
    try:
        last_price = _parse_strict_decimal(
            payload.get("lastPrice"), "lastPrice", positive=True
        )
        price_change_pct = _parse_strict_decimal(
            payload.get("priceChangePercent"), "priceChangePercent"
        )
        quote_volume = _parse_strict_decimal(
            payload.get("quoteVolume"), "quoteVolume", non_negative=True
        )
    except ValueError as exc:
        raise _SymbolFetchError(f"ticker_invalid_field:{exc}") from exc
    return last_price, price_change_pct, quote_volume


def _parse_premium_index(payload: Any, expected_symbol: str) -> Tuple[Decimal, Decimal]:
    if not isinstance(payload, dict):
        raise _SymbolFetchError("premium_index_invalid_payload")
    if payload.get("symbol") != expected_symbol:
        raise _SymbolFetchError("premium_index_symbol_mismatch")
    try:
        mark_price = _parse_strict_decimal(
            payload.get("markPrice"), "markPrice", positive=True
        )
        funding_rate = _parse_strict_decimal(
            payload.get("lastFundingRate"), "lastFundingRate"
        )
    except ValueError as exc:
        raise _SymbolFetchError(f"premium_index_invalid_field:{exc}") from exc
    return mark_price, funding_rate


def _parse_book_ticker(
    payload: Any, expected_symbol: str
) -> Tuple[Decimal, Decimal, Decimal, Decimal]:
    if not isinstance(payload, dict):
        raise _SymbolFetchError("book_ticker_invalid_payload")
    if payload.get("symbol") != expected_symbol:
        raise _SymbolFetchError("book_ticker_symbol_mismatch")
    try:
        bid_price = _parse_strict_decimal(
            payload.get("bidPrice"), "bidPrice", positive=True
        )
        bid_qty = _parse_strict_decimal(
            payload.get("bidQty"), "bidQty", non_negative=True
        )
        ask_price = _parse_strict_decimal(
            payload.get("askPrice"), "askPrice", positive=True
        )
        ask_qty = _parse_strict_decimal(
            payload.get("askQty"), "askQty", non_negative=True
        )
    except ValueError as exc:
        raise _SymbolFetchError(f"book_ticker_invalid_field:{exc}") from exc
    if bid_price > ask_price:
        raise _SymbolFetchError("book_ticker_crossed_book")
    return bid_price, bid_qty, ask_price, ask_qty


def _parse_klines(
    payload: Any,
    interval: str,
    server_time_ms: int,
    trace: EndpointTrace,
) -> IntervalKlines:
    if not isinstance(payload, list) or not payload:
        raise _SymbolFetchError(f"klines_empty_{interval}")

    closed: List[KlineCandle] = []
    provisional: Optional[KlineCandle] = None

    for row in payload:
        if not isinstance(row, list) or len(row) < 8:
            raise _SymbolFetchError(f"klines_malformed_{interval}")
        open_ms = _parse_optional_int_ms(row[0])
        close_ms = _parse_optional_int_ms(row[6])
        if open_ms is None or close_ms is None or open_ms > close_ms:
            raise _SymbolFetchError(f"klines_invalid_time_{interval}")
        try:
            open_p = _parse_strict_decimal(row[1], "open", positive=True)
            high_p = _parse_strict_decimal(row[2], "high", positive=True)
            low_p = _parse_strict_decimal(row[3], "low", positive=True)
            close_p = _parse_strict_decimal(row[4], "close", positive=True)
            vol = _parse_strict_decimal(row[5], "volume", non_negative=True)
            q_vol = _parse_strict_decimal(row[7], "quoteVolume", non_negative=True)
        except ValueError as exc:
            raise _SymbolFetchError(f"klines_invalid_value_{interval}:{exc}") from exc

        is_closed = close_ms < server_time_ms
        candle = KlineCandle(
            open_time_ms=open_ms,
            close_time_ms=close_ms,
            open_price=open_p,
            high_price=high_p,
            low_price=low_p,
            close_price=close_p,
            volume=vol,
            quote_volume=q_vol,
            is_closed=is_closed,
        )
        if is_closed:
            closed.append(candle)
        else:
            provisional = candle

    return IntervalKlines(
        interval=interval,
        closed_candles=tuple(closed),
        provisional_candle=provisional,
        trace=trace,
    )


def _fetch_symbol_snapshot(
    transport: AnalyzerBinanceTransport,
    symbol: str,
    filters: SymbolFilters,
    server_time_ms: int,
    kline_limit: int,
    deadline_monotonic: float,
) -> SymbolMarketSnapshot:
    if not symbol or not symbol.strip():
        raise _SymbolFetchError("empty_symbol")

    traces: List[EndpointTrace] = []

    ticker_resp, ticker_trace = transport.get_json(
        main.TICKER_24H_ENDPOINT,
        deadline_monotonic=deadline_monotonic,
        params={"symbol": symbol},
        symbol=symbol,
    )
    traces.append(ticker_trace)
    last_price, price_change_pct, quote_volume = _parse_24h_ticker(
        ticker_resp.payload, symbol
    )

    prem_resp, prem_trace = transport.get_json(
        PREMIUM_INDEX_ENDPOINT,
        deadline_monotonic=deadline_monotonic,
        params={"symbol": symbol},
        symbol=symbol,
    )
    traces.append(prem_trace)
    mark_price, funding_rate = _parse_premium_index(prem_resp.payload, symbol)

    book_resp, book_trace = transport.get_json(
        BOOK_TICKER_ENDPOINT,
        deadline_monotonic=deadline_monotonic,
        params={"symbol": symbol},
        symbol=symbol,
    )
    traces.append(book_trace)
    bid_price, bid_qty, ask_price, ask_qty = _parse_book_ticker(
        book_resp.payload, symbol
    )

    klines_map: Dict[str, IntervalKlines] = {}
    for interval in KLINE_INTERVALS:
        k_resp, k_trace = transport.get_json(
            KLINES_ENDPOINT,
            deadline_monotonic=deadline_monotonic,
            params={"symbol": symbol, "interval": interval, "limit": kline_limit},
            symbol=symbol,
        )
        traces.append(k_trace)
        klines_map[interval] = _parse_klines(
            k_resp.payload, interval, server_time_ms, k_trace
        )

    return SymbolMarketSnapshot(
        symbol=symbol,
        filters=filters,
        last_price=last_price,
        price_change_percent=price_change_pct,
        quote_volume_24h=quote_volume,
        mark_price=mark_price,
        funding_rate=funding_rate,
        best_bid_price=bid_price,
        best_bid_qty=bid_qty,
        best_ask_price=ask_price,
        best_ask_qty=ask_qty,
        klines=klines_map,
        traces=tuple(traces),
    )


def fetch_initial_market_data(
    report: ParsedMarketReport,
    settings: AnalyzerSettings,
    *,
    transport: Optional[AnalyzerBinanceTransport] = None,
    exchange_info_cache: Optional[ExchangeInfoCache] = None,
    deadline_monotonic: Optional[float] = None,
    session: Any = None,
    monotonic: Optional[Callable[[], float]] = None,
    utc_now: Optional[Callable[[], datetime]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    redactor: Optional[AnalyzerSecretRedactor] = None,
    max_workers: int = MAX_MARKET_DATA_WORKERS,
) -> InitialMarketDataBundle:
    """Fetch bounded public Binance market data for BTCUSDT and report symbols."""
    active_transport = transport or AnalyzerBinanceTransport(
        settings,
        session=session,
        monotonic=monotonic,
        utc_now=utc_now,
        sleep=sleep,
        redactor=redactor,
    )
    cache = exchange_info_cache or ExchangeInfoCache()
    deadline = (
        deadline_monotonic
        if deadline_monotonic is not None
        else active_transport.monotonic() + float(settings.analysis_deadline_seconds)
    )

    # 1. Authoritative Binance server time (fatal on failure)
    try:
        time_resp, time_trace = active_transport.get_json(
            main.SERVER_TIME_ENDPOINT,
            deadline_monotonic=deadline,
        )
        server_time_ms = main.parse_server_time(time_resp.payload)
    except MarketDataFatalError:
        raise
    except (MarketDataError, main.ServerTimeError) as exc:
        raise MarketDataFatalError("server_time_failed", str(exc)) from exc

    # 2. ExchangeInfo with TTL cache (fatal on failure)
    cached = cache.get_valid(active_transport.monotonic())
    if cached is not None:
        filters_by_symbol, exchange_trace = cached
    else:
        try:
            ex_resp, exchange_trace = active_transport.get_json(
                main.EXCHANGE_INFO_ENDPOINT,
                deadline_monotonic=deadline,
            )
            filters_by_symbol = parse_exchange_info_filters(ex_resp.payload)
        except MarketDataFatalError:
            raise
        except MarketDataError as exc:
            raise MarketDataFatalError("exchange_info_failed", str(exc)) from exc
        cache.set(filters_by_symbol, exchange_trace, active_transport.monotonic())

    # 3. BTCUSDT baseline (fatal on failure)
    btc_filters = filters_by_symbol.get(BTC_BASELINE_SYMBOL)
    if btc_filters is None:
        raise MarketDataFatalError("btc_baseline_ineligible_or_missing")
    try:
        btc_context = _fetch_symbol_snapshot(
            active_transport,
            BTC_BASELINE_SYMBOL,
            btc_filters,
            server_time_ms,
            settings.kline_limit_per_interval,
            deadline,
        )
    except MarketDataFatalError:
        raise
    except MarketDataError as exc:
        raise MarketDataFatalError("btc_baseline_failed", str(exc)) from exc

    # 4. Report symbols with bounded concurrency (per-symbol failures isolated)
    ordered_entries: List[Tuple[str, ParsedReportEntry]] = [
        ("strongest", entry) for entry in report.strongest
    ] + [("weakest", entry) for entry in report.weakest]

    valid_by_symbol: Dict[str, SymbolMarketSnapshot] = {}
    invalid_by_symbol: Dict[str, InvalidSymbolReport] = {}
    fetch_targets: List[Tuple[str, str, SymbolFilters]] = []

    for group, entry in ordered_entries:
        sym_filters = filters_by_symbol.get(entry.symbol)
        if sym_filters is None:
            invalid_by_symbol[entry.symbol] = InvalidSymbolReport(
                symbol=entry.symbol,
                group=group,
                reason="symbol_ineligible_or_missing_filters",
            )
        else:
            fetch_targets.append((group, entry.symbol, sym_filters))

    worker_count = max(1, min(max_workers, len(fetch_targets))) if fetch_targets else 1
    if fetch_targets:
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            future_map = {
                executor.submit(
                    _fetch_symbol_snapshot,
                    active_transport,
                    symbol,
                    sym_filters,
                    server_time_ms,
                    settings.kline_limit_per_interval,
                    deadline,
                ): (group, symbol)
                for group, symbol, sym_filters in fetch_targets
            }
            for future in as_completed(future_map):
                group, symbol = future_map[future]
                try:
                    valid_by_symbol[symbol] = future.result()
                except MarketDataHaltError:
                    raise
                except MarketDataFatalError as exc:
                    if exc.reason in ("binance_rate_limited", "rate_limit_exceeds_deadline", "analysis_deadline_exceeded"):
                        raise
                    invalid_by_symbol[symbol] = InvalidSymbolReport(
                        symbol=symbol,
                        group=group,
                        reason=exc.reason,
                    )
                except MarketDataError as exc:
                    invalid_by_symbol[symbol] = InvalidSymbolReport(
                        symbol=symbol,
                        group=group,
                        reason=exc.reason,
                    )

    strongest_snaps = tuple(
        valid_by_symbol[e.symbol]
        for e in report.strongest
        if e.symbol in valid_by_symbol
    )
    weakest_snaps = tuple(
        valid_by_symbol[e.symbol]
        for e in report.weakest
        if e.symbol in valid_by_symbol
    )
    invalid_list = tuple(
        invalid_by_symbol[e.symbol]
        for _, e in ordered_entries
        if e.symbol in invalid_by_symbol
    )

    if not strongest_snaps and not weakest_snaps:
        raise MarketDataFatalError("no_valid_symbols")

    return InitialMarketDataBundle(
        server_time_ms=server_time_ms,
        server_time_received_monotonic=time_resp.received_monotonic,
        server_time_trace=time_trace,
        exchange_info_trace=exchange_trace,
        btc_context=btc_context,
        strongest=strongest_snaps,
        weakest=weakest_snaps,
        invalid_symbols=invalid_list,
    )


@dataclass(frozen=True)
class DepthLevel:
    """Single indicative price/quantity level from /fapi/v1/depth."""

    price: Decimal
    qty: Decimal


@dataclass(frozen=True)
class IndicativeDepthSnapshot:
    """Indicative order-book depth snapshot (RPI orders excluded by Binance)."""

    symbol: str
    last_update_id: Optional[int]
    event_time_ms: Optional[int]
    transaction_time_ms: Optional[int]
    bids: Tuple[DepthLevel, ...]
    asks: Tuple[DepthLevel, ...]
    trace: EndpointTrace
    is_indicative: bool = True
    rpi_excluded_note: str = RPI_EXCLUDED_DEPTH_NOTE


@dataclass(frozen=True)
class AggTrade:
    """Normalized Binance aggregate trade record."""

    agg_id: int
    price: Decimal
    qty: Decimal
    time_ms: int


@dataclass(frozen=True)
class MarkPriceCandle:
    """Normalized Binance 1m Mark Price kline candle."""

    open_time_ms: int
    close_time_ms: int
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    close_price: Decimal


@dataclass(frozen=True)
class SelectedCandidateSpec:
    """Validated candidate parameters required for post-analysis verification."""

    direction: str
    symbol: str
    entry_1: Decimal
    stop_loss: Decimal
    tp_1: Decimal


@dataclass(frozen=True)
class FinalCandidateSnapshot:
    """Fresh post-AI snapshot for a single selected candidate."""

    symbol: str
    last_price: Decimal
    mark_price: Decimal
    best_bid_price: Decimal
    best_bid_qty: Decimal
    best_ask_price: Decimal
    best_ask_qty: Decimal
    depth: IndicativeDepthSnapshot
    traces: Tuple[EndpointTrace, ...]


@dataclass(frozen=True)
class CandidateVerificationResult:
    """Result of freshness, depth, aggTrades, and markPriceKlines verification."""

    direction: str
    symbol: str
    passed: bool
    touch_verification_complete: bool
    status_label: str
    invalid_reason: Optional[str]
    final_snapshot: Optional[FinalCandidateSnapshot]
    agg_trades_count: int
    agg_trades_pages_fetched: int
    mark_price_candles_count: int
    verification_time_ms: Optional[int]
    traces: Tuple[EndpointTrace, ...]


def _parse_depth_levels(raw_levels: Any, side: str) -> Tuple[DepthLevel, ...]:
    if not isinstance(raw_levels, list):
        raise _SymbolFetchError(f"depth_invalid_{side}")
    levels: List[DepthLevel] = []
    for item in raw_levels:
        if not isinstance(item, list) or len(item) < 2:
            raise _SymbolFetchError(f"depth_malformed_{side}_level")
        try:
            price = _parse_strict_decimal(item[0], f"depth_{side}_price", positive=True)
            qty = _parse_strict_decimal(item[1], f"depth_{side}_qty", non_negative=True)
        except ValueError as exc:
            raise _SymbolFetchError(f"depth_invalid_{side}_value:{exc}") from exc
        levels.append(DepthLevel(price=price, qty=qty))
    return tuple(levels)


def _parse_depth(
    payload: Any,
    symbol: str,
    trace: EndpointTrace,
) -> IndicativeDepthSnapshot:
    if not isinstance(payload, dict):
        raise _SymbolFetchError("depth_invalid_payload")
    bids = _parse_depth_levels(payload.get("bids"), "bids")
    asks = _parse_depth_levels(payload.get("asks"), "asks")
    return IndicativeDepthSnapshot(
        symbol=symbol,
        last_update_id=_parse_optional_int_ms(payload.get("lastUpdateId")),
        event_time_ms=_parse_optional_int_ms(payload.get("E")),
        transaction_time_ms=_parse_optional_int_ms(payload.get("T")),
        bids=bids,
        asks=asks,
        trace=trace,
    )


def _parse_agg_trades(payload: Any) -> Tuple[AggTrade, ...]:
    if not isinstance(payload, list):
        raise _SymbolFetchError("agg_trades_invalid_payload")
    trades: List[AggTrade] = []
    for row in payload:
        if not isinstance(row, dict):
            raise _SymbolFetchError("agg_trades_malformed_entry")
        agg_id = _parse_optional_int_ms(row.get("a"))
        time_ms = _parse_optional_int_ms(row.get("T"))
        if agg_id is None or time_ms is None:
            raise _SymbolFetchError("agg_trades_invalid_ids_or_time")
        try:
            price = _parse_strict_decimal(row.get("p"), "agg_trade_price", positive=True)
            qty = _parse_strict_decimal(
                row.get("q", "0"), "agg_trade_qty", non_negative=True
            )
        except ValueError as exc:
            raise _SymbolFetchError(f"agg_trades_invalid_value:{exc}") from exc
        trades.append(AggTrade(agg_id=agg_id, price=price, qty=qty, time_ms=time_ms))
    return tuple(trades)


def _parse_mark_price_klines(payload: Any) -> Tuple[MarkPriceCandle, ...]:
    if not isinstance(payload, list) or not payload:
        raise _SymbolFetchError("mark_price_klines_empty")
    candles: List[MarkPriceCandle] = []
    for row in payload:
        if not isinstance(row, list) or len(row) < 5:
            raise _SymbolFetchError("mark_price_klines_malformed")
        open_ms = _parse_optional_int_ms(row[0])
        if len(row) >= 7:
            close_ms = _parse_optional_int_ms(row[6])
        else:
            close_ms = open_ms + MARK_PRICE_KLINE_MS - 1 if open_ms is not None else None
        if open_ms is None or close_ms is None or open_ms > close_ms:
            raise _SymbolFetchError("mark_price_klines_invalid_time")
        try:
            open_p = _parse_strict_decimal(row[1], "mark_open", positive=True)
            high_p = _parse_strict_decimal(row[2], "mark_high", positive=True)
            low_p = _parse_strict_decimal(row[3], "mark_low", positive=True)
            close_p = _parse_strict_decimal(row[4], "mark_close", positive=True)
        except ValueError as exc:
            raise _SymbolFetchError(f"mark_price_klines_invalid_value:{exc}") from exc
        candles.append(
            MarkPriceCandle(
                open_time_ms=open_ms,
                close_time_ms=close_ms,
                open_price=open_p,
                high_price=high_p,
                low_price=low_p,
                close_price=close_p,
            )
        )
    return tuple(candles)


def fetch_candidate_depth(
    transport: AnalyzerBinanceTransport,
    symbol: str,
    depth_limit: int,
    deadline_monotonic: float,
) -> IndicativeDepthSnapshot:
    """Fetch indicative /fapi/v1/depth for one validated selected candidate."""
    resp, trace = transport.get_json(
        DEPTH_ENDPOINT,
        deadline_monotonic=deadline_monotonic,
        params={"symbol": symbol, "limit": depth_limit},
        symbol=symbol,
    )
    return _parse_depth(resp.payload, symbol, trace)


def fetch_final_candidate_snapshot(
    transport: AnalyzerBinanceTransport,
    symbol: str,
    depth_limit: int,
    deadline_monotonic: float,
) -> FinalCandidateSnapshot:
    """Re-fetch current last price, Mark Price, best bid/ask, and depth."""
    traces: List[EndpointTrace] = []

    ticker_resp, ticker_trace = transport.get_json(
        main.TICKER_24H_ENDPOINT,
        deadline_monotonic=deadline_monotonic,
        params={"symbol": symbol},
        symbol=symbol,
    )
    traces.append(ticker_trace)
    last_price, _, _ = _parse_24h_ticker(ticker_resp.payload, symbol)

    prem_resp, prem_trace = transport.get_json(
        PREMIUM_INDEX_ENDPOINT,
        deadline_monotonic=deadline_monotonic,
        params={"symbol": symbol},
        symbol=symbol,
    )
    traces.append(prem_trace)
    mark_price, _ = _parse_premium_index(prem_resp.payload, symbol)

    book_resp, book_trace = transport.get_json(
        BOOK_TICKER_ENDPOINT,
        deadline_monotonic=deadline_monotonic,
        params={"symbol": symbol},
        symbol=symbol,
    )
    traces.append(book_trace)
    bid_price, bid_qty, ask_price, ask_qty = _parse_book_ticker(
        book_resp.payload, symbol
    )

    depth = fetch_candidate_depth(
        transport, symbol, depth_limit, deadline_monotonic
    )
    traces.append(depth.trace)

    return FinalCandidateSnapshot(
        symbol=symbol,
        last_price=last_price,
        mark_price=mark_price,
        best_bid_price=bid_price,
        best_bid_qty=bid_qty,
        best_ask_price=ask_price,
        best_ask_qty=ask_qty,
        depth=depth,
        traces=tuple(traces),
    )


def fetch_agg_trades_window(
    transport: AnalyzerBinanceTransport,
    symbol: str,
    analysis_time_ms: int,
    verification_time_ms: int,
    deadline_monotonic: float,
) -> Tuple[Tuple[AggTrade, ...], bool, int, Tuple[EndpointTrace, ...]]:
    """Fetch /fapi/v1/aggTrades covering [analysis_time_ms, verification_time_ms].

    Page 1 uses startTime/endTime/limit=1000. Subsequent pages (up to 5 total)
    use fromId = last_agg_id + 1 WITHOUT startTime/endTime (avoiding -1128).
    Returns (trades_in_window, is_complete, pages_fetched, traces).
    """
    collected: List[AggTrade] = []
    traces: List[EndpointTrace] = []
    last_agg_id: Optional[int] = None

    for page_num in range(1, AGG_TRADES_MAX_PAGES + 1):
        if page_num == 1:
            params: Dict[str, Any] = {
                "symbol": symbol,
                "startTime": analysis_time_ms,
                "endTime": verification_time_ms,
                "limit": AGG_TRADES_PAGE_LIMIT,
            }
        else:
            assert last_agg_id is not None
            params = {
                "symbol": symbol,
                "fromId": last_agg_id + 1,
                "limit": AGG_TRADES_PAGE_LIMIT,
            }

        resp, trace = transport.get_json(
            AGG_TRADES_ENDPOINT,
            deadline_monotonic=deadline_monotonic,
            params=params,
            symbol=symbol,
        )
        traces.append(trace)
        page_trades = _parse_agg_trades(resp.payload)

        if not page_trades:
            return tuple(collected), True, page_num, tuple(traces)

        for trade in page_trades:
            if analysis_time_ms <= trade.time_ms <= verification_time_ms:
                collected.append(trade)

        newest_agg_id = page_trades[-1].agg_id
        if last_agg_id is not None and newest_agg_id <= last_agg_id:
            raise _SymbolFetchError("agg_trades_non_monotonic_id")
        last_agg_id = newest_agg_id

        if page_trades[-1].time_ms > verification_time_ms:
            return tuple(collected), True, page_num, tuple(traces)

        if len(page_trades) < AGG_TRADES_PAGE_LIMIT:
            return tuple(collected), True, page_num, tuple(traces)

    return tuple(collected), False, AGG_TRADES_MAX_PAGES, tuple(traces)


def fetch_mark_price_klines_window(
    transport: AnalyzerBinanceTransport,
    symbol: str,
    analysis_time_ms: int,
    verification_time_ms: int,
    deadline_monotonic: float,
) -> Tuple[Tuple[MarkPriceCandle, ...], EndpointTrace]:
    """Fetch 1m /fapi/v1/markPriceKlines covering [analysis_time_ms, verification_time_ms]."""
    aligned_start_ms = (analysis_time_ms // MARK_PRICE_KLINE_MS) * MARK_PRICE_KLINE_MS
    candles_needed = max(
        1,
        ((verification_time_ms - aligned_start_ms) // MARK_PRICE_KLINE_MS) + 2,
    )
    limit = min(1500, candles_needed)
    resp, trace = transport.get_json(
        MARK_PRICE_KLINES_ENDPOINT,
        deadline_monotonic=deadline_monotonic,
        params={
            "symbol": symbol,
            "interval": MARK_PRICE_KLINE_INTERVAL,
            "startTime": aligned_start_ms,
            "endTime": verification_time_ms,
            "limit": limit,
        },
        symbol=symbol,
    )
    all_candles = _parse_mark_price_klines(resp.payload)
    overlapping = tuple(
        c
        for c in all_candles
        if c.close_time_ms >= analysis_time_ms and c.open_time_ms <= verification_time_ms
    )
    if not overlapping:
        raise _SymbolFetchError("mark_price_klines_no_coverage")
    return overlapping, trace


def evaluate_candidate_touch_and_freshness(
    candidate: SelectedCandidateSpec,
    final_snapshot: FinalCandidateSnapshot,
    agg_trades: Sequence[AggTrade],
    agg_trades_complete: bool,
    mark_price_candles: Sequence[MarkPriceCandle],
    *,
    analysis_time_ms: int,
    verification_end_monotonic: float,
    max_snapshot_seconds: float,
) -> Optional[str]:
    """Pure gap-safe verification of snapshot freshness, aggTrades, and Mark Price SL.

    Returns None when the candidate passes all checks, or an explicit invalidation
    reason string when invalidated.
    """
    direction = candidate.direction.upper()
    if direction not in ("LONG", "SHORT"):
        return "invalid_candidate_direction"

    # 1. Final snapshot freshness (monotonic age of every required final trace)
    for trace in final_snapshot.traces:
        if (verification_end_monotonic - trace.received_monotonic) > max_snapshot_seconds:
            return "final_snapshot_stale"

    # 2. aggTrades completeness
    if not agg_trades_complete:
        return "agg_trades_page_cap_exceeded"

    # 3. Mark Price 1m klines coverage & SL touch (conservative on overlapping candles)
    if not mark_price_candles:
        return "mark_price_klines_no_coverage"

    for candle in mark_price_candles:
        overlaps_analysis = (
            candle.open_time_ms <= analysis_time_ms <= candle.close_time_ms
        )
        if direction == "LONG" and candle.low_price <= candidate.stop_loss:
            return (
                "mark_price_sl_ambiguous_overlap"
                if overlaps_analysis
                else "sl_touched_on_mark_price"
            )
        if direction == "SHORT" and candle.high_price >= candidate.stop_loss:
            return (
                "mark_price_sl_ambiguous_overlap"
                if overlaps_analysis
                else "sl_touched_on_mark_price"
            )

    # 4. aggTrades Entry_1 and TP_1 touch checks
    for trade in agg_trades:
        if direction == "LONG":
            if trade.price <= candidate.entry_1:
                return "entry_1_touched_before_send"
            if trade.price >= candidate.tp_1:
                return "tp_1_touched_before_send"
        else:
            if trade.price >= candidate.entry_1:
                return "entry_1_touched_before_send"
            if trade.price <= candidate.tp_1:
                return "tp_1_touched_before_send"

    # 5. Final snapshot gap-safe price side check
    final_last = final_snapshot.last_price
    final_mark = final_snapshot.mark_price
    if direction == "LONG":
        if not (
            candidate.stop_loss < candidate.entry_1 < final_last < candidate.tp_1
            and final_mark > candidate.stop_loss
        ):
            return "final_price_side_violation"
    else:
        if not (
            candidate.tp_1 < final_last < candidate.entry_1 < candidate.stop_loss
            and final_mark < candidate.stop_loss
        ):
            return "final_price_side_violation"

    return None


def verify_selected_candidate(
    candidate: SelectedCandidateSpec,
    settings: AnalyzerSettings,
    *,
    analysis_time_ms: int,
    transport: Optional[AnalyzerBinanceTransport] = None,
    deadline_monotonic: Optional[float] = None,
    session: Any = None,
    monotonic: Optional[Callable[[], float]] = None,
    utc_now: Optional[Callable[[], datetime]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    redactor: Optional[AnalyzerSecretRedactor] = None,
) -> CandidateVerificationResult:
    """Verify one selected candidate with fresh snapshots, depth, aggTrades, and Mark Price klines."""
    active_transport = transport or AnalyzerBinanceTransport(
        settings,
        session=session,
        monotonic=monotonic,
        utc_now=utc_now,
        sleep=sleep,
        redactor=redactor,
    )
    deadline = (
        deadline_monotonic
        if deadline_monotonic is not None
        else active_transport.monotonic() + float(settings.analysis_deadline_seconds)
    )
    direction = candidate.direction.upper()
    traces: List[EndpointTrace] = []
    final_snapshot: Optional[FinalCandidateSnapshot] = None
    verification_time_ms: Optional[int] = None
    agg_trades_count = 0
    agg_pages_fetched = 0
    mark_candles_count = 0

    try:
        final_snapshot = fetch_final_candidate_snapshot(
            active_transport,
            candidate.symbol,
            settings.depth_limit_selected_symbols,
            deadline,
        )
        traces.extend(final_snapshot.traces)

        time_resp, time_trace = active_transport.get_json(
            main.SERVER_TIME_ENDPOINT,
            deadline_monotonic=deadline,
        )
        traces.append(time_trace)
        verification_time_ms = main.parse_server_time(time_resp.payload)
        verification_end_monotonic = active_transport.monotonic()

        if verification_time_ms < analysis_time_ms:
            return CandidateVerificationResult(
                direction=direction,
                symbol=candidate.symbol,
                passed=False,
                touch_verification_complete=False,
                status_label="GAGAL",
                invalid_reason="invalid_verification_window",
                final_snapshot=final_snapshot,
                agg_trades_count=0,
                agg_trades_pages_fetched=0,
                mark_price_candles_count=0,
                verification_time_ms=verification_time_ms,
                traces=tuple(traces),
            )

        agg_trades, agg_complete, agg_pages_fetched, agg_traces = fetch_agg_trades_window(
            active_transport,
            candidate.symbol,
            analysis_time_ms,
            verification_time_ms,
            deadline,
        )
        traces.extend(agg_traces)
        agg_trades_count = len(agg_trades)

        mark_candles, mark_trace = fetch_mark_price_klines_window(
            active_transport,
            candidate.symbol,
            analysis_time_ms,
            verification_time_ms,
            deadline,
        )
        traces.append(mark_trace)
        mark_candles_count = len(mark_candles)

        invalid_reason = evaluate_candidate_touch_and_freshness(
            candidate,
            final_snapshot,
            agg_trades,
            agg_complete,
            mark_candles,
            analysis_time_ms=analysis_time_ms,
            verification_end_monotonic=verification_end_monotonic,
            max_snapshot_seconds=float(settings.market_data_max_snapshot_seconds),
        )
        passed = invalid_reason is None
        return CandidateVerificationResult(
            direction=direction,
            symbol=candidate.symbol,
            passed=passed,
            touch_verification_complete=agg_complete,
            status_label="LOLOS" if passed else "GAGAL",
            invalid_reason=invalid_reason,
            final_snapshot=final_snapshot,
            agg_trades_count=agg_trades_count,
            agg_trades_pages_fetched=agg_pages_fetched,
            mark_price_candles_count=mark_candles_count,
            verification_time_ms=verification_time_ms,
            traces=tuple(traces),
        )
    except MarketDataHaltError:
        raise
    except (MarketDataError, main.ServerTimeError) as exc:
        reason = exc.reason if isinstance(exc, MarketDataError) else "server_time_failed"
        return CandidateVerificationResult(
            direction=direction,
            symbol=candidate.symbol,
            passed=False,
            touch_verification_complete=False,
            status_label="GAGAL",
            invalid_reason=f"verification_incomplete:{reason}",
            final_snapshot=final_snapshot,
            agg_trades_count=agg_trades_count,
            agg_trades_pages_fetched=agg_pages_fetched,
            mark_price_candles_count=mark_candles_count,
            verification_time_ms=verification_time_ms,
            traces=tuple(traces),
        )


def verify_selected_candidates(
    candidates: Sequence[SelectedCandidateSpec],
    settings: AnalyzerSettings,
    *,
    analysis_time_ms: int,
    transport: Optional[AnalyzerBinanceTransport] = None,
    deadline_monotonic: Optional[float] = None,
    session: Any = None,
    monotonic: Optional[Callable[[], float]] = None,
    utc_now: Optional[Callable[[], datetime]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    redactor: Optional[AnalyzerSecretRedactor] = None,
) -> Dict[str, CandidateVerificationResult]:
    """Verify selected LONG/SHORT candidates sequentially using a shared transport."""
    active_transport = transport or AnalyzerBinanceTransport(
        settings,
        session=session,
        monotonic=monotonic,
        utc_now=utc_now,
        sleep=sleep,
        redactor=redactor,
    )
    deadline = (
        deadline_monotonic
        if deadline_monotonic is not None
        else active_transport.monotonic() + float(settings.analysis_deadline_seconds)
    )
    results: Dict[str, CandidateVerificationResult] = {}
    for candidate in candidates:
        res = verify_selected_candidate(
            candidate,
            settings,
            analysis_time_ms=analysis_time_ms,
            transport=active_transport,
            deadline_monotonic=deadline,
        )
        results[res.direction] = res
    return results


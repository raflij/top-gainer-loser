"""Unit tests for analyzer/market_data.py (US-004)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import threading
import unittest
from typing import Any, Dict, List, Optional, Tuple

import requests

import main
from analyzer.market_data import (
    BTC_BASELINE_SYMBOL,
    EXCHANGE_INFO_CACHE_TTL_SECONDS,
    AnalyzerBinanceTransport,
    ExchangeInfoCache,
    MarketDataFatalError,
    MarketDataHaltError,
    fetch_initial_market_data,
    parse_exchange_info_filters,
)
from analyzer.report_parser import ParsedMarketReport, ParsedReportEntry
from analyzer.settings import AnalyzerSettings


class _FakeClock:
    def __init__(self, initial_mono: float = 100.0) -> None:
        self._lock = threading.Lock()
        self.mono = initial_mono
        self.utc = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        self.sleeps: List[float] = []

    def monotonic(self) -> float:
        with self._lock:
            return self.mono

    def utc_now(self) -> datetime:
        with self._lock:
            return self.utc

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            self.mono += seconds
            self.utc += timedelta(seconds=seconds)


class _FakeResponse:
    def __init__(
        self,
        status_code: int,
        payload: Any,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self) -> Any:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _FakeSession:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self._lock = threading.Lock()
        self.calls: List[Tuple[str, Optional[Dict[str, Any]], float]] = []

    def get(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 0.0,
    ) -> _FakeResponse:
        with self._lock:
            self.calls.append((url, dict(params) if params is not None else None, timeout))
        result = self._handler(url, params, timeout)
        if isinstance(result, Exception):
            raise result
        return result


def _make_settings(**overrides: Any) -> AnalyzerSettings:
    defaults: Dict[str, Any] = dict(
        telegram_allowed_user_ids=(123456,),
        max_report_age_minutes=60,
        signal_validity_minutes=5,
        analysis_deadline_seconds=90,
        market_data_timeout_seconds=25,
        market_data_max_snapshot_seconds=15,
        kline_limit_per_interval=5,
        depth_limit_selected_symbols=20,
        sl_reference_price_type="MARK_PRICE",
        leverage_reference=20,
        margin_mode_reference="CROSS",
        ai_max_calls_per_analysis=2,
        ai_messages_url="https://api.anthropic.com/v1/messages",
        ai_model="claude-sonnet-4-20250514",
        ai_api_version="2023-06-01",
        ai_auth_mode="x-api-key",
        ai_max_tokens=4096,
        ai_timeout_seconds=30,
        ai_structured_output_supported=False,
        position_margin_allocation_pct=Decimal("1.5"),
        target_rr=Decimal("1.5"),
        entry_allocation_split={"entry_1": Decimal("50"), "entry_2": Decimal("50")},
        reference_margin_total_usdt=None,
    )
    defaults.update(overrides)
    return AnalyzerSettings(**defaults)


def _make_report() -> ParsedMarketReport:
    strongest = tuple(
        ParsedReportEntry(
            position=i,
            symbol=f"STR{i}USDT",
            price_change_percent=Decimal("10.0"),
            report_price=Decimal("1.5"),
            quote_volume_usdt=Decimal("50000000"),
        )
        for i in range(1, 6)
    )
    weakest = tuple(
        ParsedReportEntry(
            position=i,
            symbol=f"WEK{i}USDT",
            price_change_percent=Decimal("-10.0"),
            report_price=Decimal("2.5"),
            quote_volume_usdt=Decimal("40000000"),
        )
        for i in range(1, 6)
    )
    return ParsedMarketReport(
        report_time=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
        source_timezone_label="UTC",
        strongest=strongest,
        weakest=weakest,
    )


def _exchange_symbol_entry(
    symbol: str,
    *,
    status: str = "TRADING",
    contract_type: str = "PERPETUAL",
    quote_asset: str = "USDT",
    margin_asset: str = "USDT",
    tick_size: Any = "0.001",
    step_size: Any = "0.1",
    min_qty: Any = "0.1",
    max_qty: Any = "10000",
    min_notional: Any = "5",
) -> Dict[str, Any]:
    return {
        "symbol": symbol,
        "status": status,
        "contractType": contract_type,
        "quoteAsset": quote_asset,
        "marginAsset": margin_asset,
        "pricePrecision": 99,
        "quantityPrecision": 99,
        "filters": [
            {"filterType": "PRICE_FILTER", "tickSize": tick_size},
            {
                "filterType": "LOT_SIZE",
                "stepSize": step_size,
                "minQty": min_qty,
                "maxQty": max_qty,
            },
            {"filterType": "MIN_NOTIONAL", "notional": min_notional},
        ],
    }


def _default_handler(
    server_time_ms: int = 1_700_000_060_000,
    extra_symbols: Optional[List[Dict[str, Any]]] = None,
    symbol_override: Optional[Any] = None,
):
    symbols = [_exchange_symbol_entry(BTC_BASELINE_SYMBOL)]
    for i in range(1, 6):
        symbols.append(_exchange_symbol_entry(f"STR{i}USDT"))
        symbols.append(_exchange_symbol_entry(f"WEK{i}USDT"))
    if extra_symbols:
        symbols = extra_symbols

    def handler(
        url: str, params: Optional[Dict[str, Any]], timeout: float
    ) -> _FakeResponse:
        if symbol_override is not None:
            override = symbol_override(url, params, timeout)
            if override is not None:
                return override

        if url.endswith("/fapi/v1/time"):
            return _FakeResponse(
                200,
                {"serverTime": server_time_ms},
                headers={"X-MBX-USED-WEIGHT-1M": "1"},
            )
        if url.endswith("/fapi/v1/exchangeInfo"):
            return _FakeResponse(
                200,
                {"symbols": symbols},
                headers={"X-MBX-USED-WEIGHT-1M": "2"},
            )
        sym = (params or {}).get("symbol")
        if url.endswith("/fapi/v1/ticker/24hr"):
            return _FakeResponse(
                200,
                {
                    "symbol": sym,
                    "lastPrice": "100.5",
                    "priceChangePercent": "5.2",
                    "volume": "999",
                    "quoteVolume": "12345678.90",
                    "closeTime": server_time_ms - 100,
                },
            )
        if url.endswith("/fapi/v1/premiumIndex"):
            return _FakeResponse(
                200,
                {
                    "symbol": sym,
                    "markPrice": "100.4",
                    "lastFundingRate": "0.0001",
                    "time": server_time_ms - 50,
                },
            )
        if url.endswith("/fapi/v1/ticker/bookTicker"):
            return _FakeResponse(
                200,
                {
                    "symbol": sym,
                    "bidPrice": "100.3",
                    "bidQty": "12.5",
                    "askPrice": "100.5",
                    "askQty": "8.0",
                    "time": server_time_ms - 25,
                },
            )
        if url.endswith("/fapi/v1/klines"):
            # 2 closed candles + 1 open provisional candle
            rows = [
                [
                    server_time_ms - 120_000,
                    "99.0",
                    "100.0",
                    "98.5",
                    "99.5",
                    "10",
                    server_time_ms - 60_001,
                    "995.0",
                ],
                [
                    server_time_ms - 60_000,
                    "99.5",
                    "101.0",
                    "99.0",
                    "100.2",
                    "15",
                    server_time_ms - 1,
                    "1503.0",
                ],
                [
                    server_time_ms,
                    "100.2",
                    "100.8",
                    "100.0",
                    "100.5",
                    "5",
                    server_time_ms + 59_999,
                    "502.5",
                ],
            ]
            return _FakeResponse(200, rows)
        raise AssertionError(f"Unexpected URL: {url}")

    return handler


class TestMarketDataFetcher(unittest.TestCase):
    def test_happy_path_quote_volume_provisional_candles_and_no_empty_24hr(self) -> None:
        clock = _FakeClock()
        session = _FakeSession(_default_handler())
        settings = _make_settings()
        report = _make_report()

        bundle = fetch_initial_market_data(
            report,
            settings,
            session=session,
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )

        self.assertEqual(bundle.btc_context.symbol, BTC_BASELINE_SYMBOL)
        self.assertEqual(len(bundle.strongest), 5)
        self.assertEqual(len(bundle.weakest), 5)
        self.assertEqual(bundle.invalid_symbols, ())

        first = bundle.strongest[0]
        self.assertEqual(first.quote_volume_24h, Decimal("12345678.90"))
        self.assertEqual(first.filters.tick_size, Decimal("0.001"))
        self.assertEqual(first.filters.step_size, Decimal("0.1"))
        self.assertEqual(first.filters.min_qty, Decimal("0.1"))
        self.assertEqual(first.filters.max_qty, Decimal("10000"))
        self.assertEqual(first.filters.min_notional, Decimal("5"))

        k1m = first.klines["1m"]
        self.assertEqual(len(k1m.closed_candles), 2)
        self.assertIsNotNone(k1m.provisional_candle)
        assert k1m.provisional_candle is not None
        self.assertFalse(k1m.provisional_candle.is_closed)
        self.assertTrue(all(c.is_closed for c in k1m.closed_candles))

        # Verify ticker/24hr was never called without a symbol
        ticker_calls = [c for c in session.calls if c[0].endswith("/fapi/v1/ticker/24hr")]
        self.assertEqual(len(ticker_calls), 11)  # BTCUSDT + 10 report symbols
        for _, params, _ in ticker_calls:
            self.assertIsNotNone(params)
            assert params is not None
            self.assertTrue(params.get("symbol"))

    def test_exchange_info_cache_ttl_reuses_and_refreshes(self) -> None:
        clock = _FakeClock()
        session = _FakeSession(_default_handler())
        settings = _make_settings()
        report = _make_report()
        cache = ExchangeInfoCache(ttl_seconds=EXCHANGE_INFO_CACHE_TTL_SECONDS)

        fetch_initial_market_data(
            report,
            settings,
            exchange_info_cache=cache,
            session=session,
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )
        clock.mono += 600.0  # 10 min < 15 min TTL
        fetch_initial_market_data(
            report,
            settings,
            exchange_info_cache=cache,
            session=session,
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )
        ex_calls_before = [c for c in session.calls if c[0].endswith("/fapi/v1/exchangeInfo")]
        self.assertEqual(len(ex_calls_before), 1)

        clock.mono += 400.0  # total 1000s >= 900s TTL
        fetch_initial_market_data(
            report,
            settings,
            exchange_info_cache=cache,
            session=session,
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )
        ex_calls_after = [c for c in session.calls if c[0].endswith("/fapi/v1/exchangeInfo")]
        self.assertEqual(len(ex_calls_after), 2)

    def test_exchange_info_rejects_tradifi_and_non_strict_filters(self) -> None:
        payload = {
            "symbols": [
                _exchange_symbol_entry("GOODUSDT"),
                _exchange_symbol_entry("TRADUSDT", contract_type="TRADIFI_PERPETUAL"),
                _exchange_symbol_entry("BOOLTICKUSDT", tick_size=True),
                _exchange_symbol_entry("FLOATTICKUSDT", tick_size=0.01),
            ]
        }
        parsed = parse_exchange_info_filters(payload)
        self.assertEqual(list(parsed.keys()), ["GOODUSDT"])

    def test_per_symbol_failure_keeps_other_symbols_and_allows_one_direction(self) -> None:
        def override(url: str, params: Optional[Dict[str, Any]], timeout: float):
            sym = (params or {}).get("symbol")
            if sym and sym.startswith("WEK"):
                return _FakeResponse(400, {"code": -1121, "msg": "Invalid symbol."})
            if sym == "STR2USDT" and url.endswith("/fapi/v1/premiumIndex"):
                return _FakeResponse(500, {"msg": "internal error"})
            return None

        clock = _FakeClock()
        session = _FakeSession(_default_handler(symbol_override=override))
        bundle = fetch_initial_market_data(
            _make_report(),
            _make_settings(),
            session=session,
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )

        self.assertEqual([s.symbol for s in bundle.strongest], ["STR1USDT", "STR3USDT", "STR4USDT", "STR5USDT"])
        self.assertEqual(bundle.weakest, ())
        invalid_syms = {item.symbol for item in bundle.invalid_symbols}
        self.assertIn("STR2USDT", invalid_syms)
        self.assertEqual(len(invalid_syms), 6)

    def test_both_groups_empty_raises_fatal(self) -> None:
        def override(url: str, params: Optional[Dict[str, Any]], timeout: float):
            sym = (params or {}).get("symbol")
            if sym and sym != BTC_BASELINE_SYMBOL:
                return _FakeResponse(400, {"msg": "bad"})
            return None

        clock = _FakeClock()
        session = _FakeSession(_default_handler(symbol_override=override))
        with self.assertRaises(MarketDataFatalError) as ctx:
            fetch_initial_market_data(
                _make_report(),
                _make_settings(),
                session=session,
                monotonic=clock.monotonic,
                utc_now=clock.utc_now,
                sleep=clock.sleep,
            )
        self.assertEqual(ctx.exception.reason, "no_valid_symbols")

    def test_btc_or_time_failure_is_fatal(self) -> None:
        def override_time(url: str, params: Optional[Dict[str, Any]], timeout: float):
            if url.endswith("/fapi/v1/time"):
                return _FakeResponse(503, {"msg": "unavailable"})
            return None

        clock = _FakeClock()
        with self.assertRaises(MarketDataFatalError):
            fetch_initial_market_data(
                _make_report(),
                _make_settings(),
                session=_FakeSession(_default_handler(symbol_override=override_time)),
                monotonic=clock.monotonic,
                utc_now=clock.utc_now,
                sleep=clock.sleep,
            )

        def override_btc(url: str, params: Optional[Dict[str, Any]], timeout: float):
            if (params or {}).get("symbol") == BTC_BASELINE_SYMBOL:
                return _FakeResponse(500, {"msg": "btc error"})
            return None

        with self.assertRaises(MarketDataFatalError):
            fetch_initial_market_data(
                _make_report(),
                _make_settings(),
                session=_FakeSession(_default_handler(symbol_override=override_btc)),
                monotonic=clock.monotonic,
                utc_now=clock.utc_now,
                sleep=clock.sleep,
            )

    def test_legacy_state_and_client_never_mutated_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            initial_state = {
                "next_fetch_not_before_utc": None,
                "binance_418_halt": False,
                "blocked_at_utc": None,
                "blocked_until_utc": None,
            }
            state_path.write_text(json.dumps(initial_state), encoding="utf-8")
            legacy_store = main.RuntimeStateStore(state_path, main.RuntimeState())
            legacy_client = main.BinanceClient(
                settings=main.Settings(
                    check_interval_minutes=60,
                    time_reference="UTC",
                    min_quote_volume_usdt=Decimal("1000"),
                    request_timeout_seconds=10,
                    max_retries=1,
                    retry_delays_seconds=(1,),
                    max_data_age_minutes=60,
                    log_retention_files=7,
                    excluded_assets=(),
                ),
                store=legacy_store,
                events=main.MonitorLogger(
                    main.logging.getLogger("test.legacy"),
                    main.SecretRedactor(telegram_bot_token="123:abc", telegram_chat_id="1"),
                ),
                session=_FakeSession(_default_handler()),
            )

            def override_418(url: str, params: Optional[Dict[str, Any]], timeout: float):
                if url.endswith("/fapi/v1/time"):
                    return _FakeResponse(418, {"msg": "banned"}, headers={"Retry-After": "120"})
                return None

            clock = _FakeClock()
            with self.assertRaises(MarketDataHaltError):
                fetch_initial_market_data(
                    _make_report(),
                    _make_settings(),
                    session=_FakeSession(_default_handler(symbol_override=override_418)),
                    monotonic=clock.monotonic,
                    utc_now=clock.utc_now,
                    sleep=clock.sleep,
                )

            # Legacy store & file remain untouched
            self.assertFalse(legacy_store.state.binance_418_halt)
            self.assertIsNone(legacy_store.state.next_fetch_not_before_utc)
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), initial_state)
            self.assertIsNone(legacy_client._round_error)

    def test_http_429_backoff_within_deadline_and_fail_past_deadline(self) -> None:
        attempts = {"count": 0}

        def handler_429_ok(url: str, params: Optional[Dict[str, Any]], timeout: float):
            if url.endswith("/fapi/v1/time"):
                attempts["count"] += 1
                if attempts["count"] == 1:
                    return _FakeResponse(429, {"msg": "slow down"}, headers={"Retry-After": "3"})
            return _default_handler()(url, params, timeout)

        clock = _FakeClock()
        bundle = fetch_initial_market_data(
            _make_report(),
            _make_settings(analysis_deadline_seconds=90),
            session=_FakeSession(handler_429_ok),
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )
        self.assertEqual(attempts["count"], 2)
        self.assertEqual(clock.sleeps, [3.0])
        self.assertEqual(len(bundle.strongest), 5)

        # Retry-After > remaining deadline fails immediately without sleeping
        def handler_429_too_long(url: str, params: Optional[Dict[str, Any]], timeout: float):
            if url.endswith("/fapi/v1/time"):
                return _FakeResponse(429, {"msg": "slow down"}, headers={"Retry-After": "120"})
            return _default_handler()(url, params, timeout)

        clock2 = _FakeClock()
        with self.assertRaises(MarketDataFatalError) as ctx:
            fetch_initial_market_data(
                _make_report(),
                _make_settings(analysis_deadline_seconds=30),
                session=_FakeSession(handler_429_too_long),
                monotonic=clock2.monotonic,
                utc_now=clock2.utc_now,
                sleep=clock2.sleep,
            )
        self.assertEqual(ctx.exception.reason, "binance_rate_limited")
        self.assertEqual(clock2.sleeps, [])

    def test_timeout_capped_by_remaining_deadline(self) -> None:
        clock = _FakeClock(initial_mono=100.0)
        session = _FakeSession(_default_handler())
        settings = _make_settings(market_data_timeout_seconds=25)
        transport = AnalyzerBinanceTransport(
            settings,
            session=session,
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )
        transport.get_json("/fapi/v1/time", deadline_monotonic=107.0)
        self.assertEqual(session.calls[0][2], 7.0)


if __name__ == "__main__":
    unittest.main()

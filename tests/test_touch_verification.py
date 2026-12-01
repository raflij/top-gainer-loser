"""Unit tests for selected-candidate depth and post-analysis touch verification (US-005)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import threading
import unittest
from typing import Any, Dict, List, Optional, Tuple

import requests

import main
from analyzer.market_data import (
    AGG_TRADES_MAX_PAGES,
    AGG_TRADES_PAGE_LIMIT,
    DEPTH_ENDPOINT,
    MarketDataHaltError,
    SelectedCandidateSpec,
    verify_selected_candidate,
    verify_selected_candidates,
)
from analyzer.settings import AnalyzerSettings


class _FakeClock:
    def __init__(self, initial_mono: float = 100.0) -> None:
        self._lock = threading.Lock()
        self.mono = initial_mono
        self.utc = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)

    def monotonic(self) -> float:
        with self._lock:
            return self.mono

    def utc_now(self) -> datetime:
        with self._lock:
            return self.utc

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.mono += seconds
            self.utc += timedelta(seconds=seconds)

    def advance(self, seconds: float) -> None:
        with self._lock:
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


ANALYSIS_MS = 1_700_000_030_000
VERIFICATION_MS = 1_700_000_040_000
CANDLE_OPEN_MS = 1_700_000_000_000  # 1m candle overlapping ANALYSIS_MS (if 60s aligned)
CANDLE_ALIGNED_OPEN_MS = (ANALYSIS_MS // 60_000) * 60_000
CANDLE_ALIGNED_CLOSE_MS = CANDLE_ALIGNED_OPEN_MS + 59_999


class TouchVerificationTests(unittest.TestCase):
    def _long_candidate(self, symbol: str = "ETHUSDT") -> SelectedCandidateSpec:
        return SelectedCandidateSpec(
            direction="LONG",
            symbol=symbol,
            entry_1=Decimal("2000.00"),
            stop_loss=Decimal("1980.00"),
            tp_1=Decimal("2030.00"),
        )

    def _short_candidate(self, symbol: str = "SOLUSDT") -> SelectedCandidateSpec:
        return SelectedCandidateSpec(
            direction="SHORT",
            symbol=symbol,
            entry_1=Decimal("100.00"),
            stop_loss=Decimal("102.00"),
            tp_1=Decimal("97.00"),
        )

    def _default_handler(
        self,
        *,
        long_last: str = "2005.00",
        long_mark: str = "2004.50",
        short_last: str = "99.50",
        short_mark: str = "99.60",
        agg_trades_by_symbol: Optional[Dict[str, List[Dict[str, Any]]]] = None,
        mark_klines_by_symbol: Optional[Dict[str, List[List[Any]]]] = None,
        clock: Optional[_FakeClock] = None,
        advance_on_time_seconds: float = 0.0,
    ) -> Any:
        def handler(url: str, params: Optional[Dict[str, Any]], timeout: float) -> _FakeResponse:
            if url.endswith("/fapi/v1/time"):
                if clock is not None and advance_on_time_seconds > 0:
                    clock.advance(advance_on_time_seconds)
                return _FakeResponse(200, {"serverTime": VERIFICATION_MS})

            sym = (params or {}).get("symbol", "")
            if url.endswith("/fapi/v1/ticker/24hr"):
                lp = long_last if sym == "ETHUSDT" else short_last
                return _FakeResponse(
                    200,
                    {
                        "symbol": sym,
                        "lastPrice": lp,
                        "priceChangePercent": "2.50",
                        "quoteVolume": "50000000",
                    },
                )
            if url.endswith("/fapi/v1/premiumIndex"):
                mp = long_mark if sym == "ETHUSDT" else short_mark
                return _FakeResponse(
                    200,
                    {"symbol": sym, "markPrice": mp, "lastFundingRate": "0.0001"},
                )
            if url.endswith("/fapi/v1/ticker/bookTicker"):
                if sym == "ETHUSDT":
                    return _FakeResponse(
                        200,
                        {
                            "symbol": sym,
                            "bidPrice": "2004.90",
                            "bidQty": "10",
                            "askPrice": "2005.10",
                            "askQty": "12",
                        },
                    )
                return _FakeResponse(
                    200,
                    {
                        "symbol": sym,
                        "bidPrice": "99.45",
                        "bidQty": "20",
                        "askPrice": "99.55",
                        "askQty": "15",
                    },
                )
            if url.endswith(DEPTH_ENDPOINT):
                return _FakeResponse(
                    200,
                    {
                        "lastUpdateId": 999,
                        "E": VERIFICATION_MS,
                        "T": VERIFICATION_MS - 50,
                        "bids": [["2004.90", "5.0"]] if sym == "ETHUSDT" else [["99.45", "10.0"]],
                        "asks": [["2005.10", "6.0"]] if sym == "ETHUSDT" else [["99.55", "11.0"]],
                    },
                )
            if url.endswith("/fapi/v1/aggTrades"):
                if agg_trades_by_symbol and sym in agg_trades_by_symbol:
                    return _FakeResponse(200, agg_trades_by_symbol[sym])
                p = "2005.00" if sym == "ETHUSDT" else "99.50"
                return _FakeResponse(
                    200,
                    [{"a": 1, "p": p, "q": "1.0", "T": ANALYSIS_MS + 1000}],
                )
            if url.endswith("/fapi/v1/markPriceKlines"):
                if mark_klines_by_symbol and sym in mark_klines_by_symbol:
                    return _FakeResponse(200, mark_klines_by_symbol[sym])
                if sym == "ETHUSDT":
                    return _FakeResponse(
                        200,
                        [[CANDLE_ALIGNED_OPEN_MS, "2004", "2008", "1995", "2005", "0", CANDLE_ALIGNED_CLOSE_MS]],
                    )
                return _FakeResponse(
                    200,
                    [[CANDLE_ALIGNED_OPEN_MS, "99.5", "101.0", "99.0", "99.6", "0", CANDLE_ALIGNED_CLOSE_MS]],
                )
            raise AssertionError(f"Unexpected URL: {url}")

        return handler

    def test_depth_scope_and_long_short_pass(self) -> None:
        settings = _make_settings(depth_limit_selected_symbols=20)
        clock = _FakeClock()
        session = _FakeSession(self._default_handler())

        results = verify_selected_candidates(
            [self._long_candidate(), self._short_candidate()],
            settings,
            analysis_time_ms=ANALYSIS_MS,
            session=session,
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )

        self.assertTrue(results["LONG"].passed)
        self.assertEqual(results["LONG"].status_label, "LOLOS")
        self.assertTrue(results["LONG"].touch_verification_complete)
        self.assertIsNotNone(results["LONG"].final_snapshot)
        assert results["LONG"].final_snapshot is not None
        self.assertTrue(results["LONG"].final_snapshot.depth.is_indicative)
        self.assertIn("RPI", results["LONG"].final_snapshot.depth.rpi_excluded_note)

        self.assertTrue(results["SHORT"].passed)
        self.assertEqual(results["SHORT"].status_label, "LOLOS")

        depth_calls = [c for c in session.calls if c[0].endswith(DEPTH_ENDPOINT)]
        self.assertEqual(len(depth_calls), 2)
        self.assertEqual(
            {(c[1] or {}).get("symbol"): (c[1] or {}).get("limit") for c in depth_calls},
            {"ETHUSDT": 20, "SOLUSDT": 20},
        )

    def test_final_snapshot_staleness_invalidates_candidate(self) -> None:
        settings = _make_settings(market_data_max_snapshot_seconds=15)
        clock = _FakeClock()
        session = _FakeSession(
            self._default_handler(clock=clock, advance_on_time_seconds=16.0)
        )

        res = verify_selected_candidate(
            self._long_candidate(),
            settings,
            analysis_time_ms=ANALYSIS_MS,
            session=session,
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )

        self.assertFalse(res.passed)
        self.assertEqual(res.status_label, "GAGAL")
        self.assertEqual(res.invalid_reason, "final_snapshot_stale")

    def test_agg_trades_pagination_uses_from_id_without_start_or_end_time(self) -> None:
        settings = _make_settings()
        clock = _FakeClock()
        agg_calls: List[Optional[Dict[str, Any]]] = []

        base_handler = self._default_handler()

        def handler(url: str, params: Optional[Dict[str, Any]], timeout: float) -> _FakeResponse:
            if url.endswith("/fapi/v1/aggTrades"):
                agg_calls.append(dict(params) if params else None)
                if len(agg_calls) == 1:
                    page1 = [
                        {"a": 100 + i, "p": "2005.00", "q": "0.1", "T": ANALYSIS_MS + 100 + i}
                        for i in range(AGG_TRADES_PAGE_LIMIT)
                    ]
                    return _FakeResponse(200, page1)
                return _FakeResponse(
                    200,
                    [{"a": 100 + AGG_TRADES_PAGE_LIMIT, "p": "2006.00", "q": "0.1", "T": VERIFICATION_MS + 1}],
                )
            return base_handler(url, params, timeout)

        res = verify_selected_candidate(
            self._long_candidate(),
            settings,
            analysis_time_ms=ANALYSIS_MS,
            session=_FakeSession(handler),
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )

        self.assertTrue(res.passed)
        self.assertEqual(res.agg_trades_pages_fetched, 2)
        self.assertEqual(len(agg_calls), 2)
        # Page 1 has startTime & endTime & limit
        self.assertEqual(agg_calls[0]["startTime"], ANALYSIS_MS)
        self.assertEqual(agg_calls[0]["endTime"], VERIFICATION_MS)
        self.assertEqual(agg_calls[0]["limit"], AGG_TRADES_PAGE_LIMIT)
        # Page 2 has fromId = last_agg_id + 1 and NO startTime/endTime
        self.assertEqual(agg_calls[1]["fromId"], 100 + AGG_TRADES_PAGE_LIMIT)
        self.assertNotIn("startTime", agg_calls[1])
        self.assertNotIn("endTime", agg_calls[1])

    def test_agg_trades_page_cap_invalidates_candidate(self) -> None:
        settings = _make_settings()
        clock = _FakeClock()
        base_handler = self._default_handler()
        page_counter = {"n": 0}

        def handler(url: str, params: Optional[Dict[str, Any]], timeout: float) -> _FakeResponse:
            if url.endswith("/fapi/v1/aggTrades"):
                page_counter["n"] += 1
                start_id = (page_counter["n"] - 1) * AGG_TRADES_PAGE_LIMIT + 1
                return _FakeResponse(
                    200,
                    [
                        {"a": start_id + i, "p": "2005.00", "q": "0.1", "T": ANALYSIS_MS + 1000}
                        for i in range(AGG_TRADES_PAGE_LIMIT)
                    ],
                )
            return base_handler(url, params, timeout)

        res = verify_selected_candidate(
            self._long_candidate(),
            settings,
            analysis_time_ms=ANALYSIS_MS,
            session=_FakeSession(handler),
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )

        self.assertFalse(res.passed)
        self.assertFalse(res.touch_verification_complete)
        self.assertEqual(res.agg_trades_pages_fetched, AGG_TRADES_MAX_PAGES)
        self.assertEqual(res.invalid_reason, "agg_trades_page_cap_exceeded")

    def test_long_entry_tp_sl_and_ambiguous_overlap_invalidations(self) -> None:
        settings = _make_settings()
        clock = _FakeClock()

        # Entry_1 touched (price <= entry_1)
        res_entry = verify_selected_candidate(
            self._long_candidate(),
            settings,
            analysis_time_ms=ANALYSIS_MS,
            session=_FakeSession(
                self._default_handler(
                    agg_trades_by_symbol={
                        "ETHUSDT": [{"a": 1, "p": "2000.00", "q": "1", "T": ANALYSIS_MS + 500}]
                    }
                )
            ),
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )
        self.assertFalse(res_entry.passed)
        self.assertEqual(res_entry.invalid_reason, "entry_1_touched_before_send")

        # TP_1 touched (price >= tp_1)
        res_tp = verify_selected_candidate(
            self._long_candidate(),
            settings,
            analysis_time_ms=ANALYSIS_MS,
            session=_FakeSession(
                self._default_handler(
                    agg_trades_by_symbol={
                        "ETHUSDT": [{"a": 1, "p": "2030.00", "q": "1", "T": ANALYSIS_MS + 500}]
                    }
                )
            ),
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )
        self.assertFalse(res_tp.passed)
        self.assertEqual(res_tp.invalid_reason, "tp_1_touched_before_send")

        # Ambiguous overlapping 1m Mark Price candle reaching SL
        res_sl_overlap = verify_selected_candidate(
            self._long_candidate(),
            settings,
            analysis_time_ms=ANALYSIS_MS,
            session=_FakeSession(
                self._default_handler(
                    mark_klines_by_symbol={
                        "ETHUSDT": [
                            [CANDLE_ALIGNED_OPEN_MS, "2004", "2008", "1980.00", "2005", "0", CANDLE_ALIGNED_CLOSE_MS]
                        ]
                    }
                )
            ),
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )
        self.assertFalse(res_sl_overlap.passed)
        self.assertEqual(res_sl_overlap.invalid_reason, "mark_price_sl_ambiguous_overlap")

        # Final price side check violation (final_last_price <= entry_1)
        res_final = verify_selected_candidate(
            self._long_candidate(),
            settings,
            analysis_time_ms=ANALYSIS_MS,
            session=_FakeSession(self._default_handler(long_last="1999.00")),
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )
        self.assertFalse(res_final.passed)
        self.assertEqual(res_final.invalid_reason, "final_price_side_violation")

    def test_short_entry_tp_sl_and_final_side_invalidations(self) -> None:
        settings = _make_settings()
        clock = _FakeClock()

        # Entry_1 touched (price >= entry_1)
        res_entry = verify_selected_candidate(
            self._short_candidate(),
            settings,
            analysis_time_ms=ANALYSIS_MS,
            session=_FakeSession(
                self._default_handler(
                    agg_trades_by_symbol={
                        "SOLUSDT": [{"a": 1, "p": "100.00", "q": "1", "T": ANALYSIS_MS + 500}]
                    }
                )
            ),
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )
        self.assertFalse(res_entry.passed)
        self.assertEqual(res_entry.invalid_reason, "entry_1_touched_before_send")

        # TP_1 touched (price <= tp_1)
        res_tp = verify_selected_candidate(
            self._short_candidate(),
            settings,
            analysis_time_ms=ANALYSIS_MS,
            session=_FakeSession(
                self._default_handler(
                    agg_trades_by_symbol={
                        "SOLUSDT": [{"a": 1, "p": "97.00", "q": "1", "T": ANALYSIS_MS + 500}]
                    }
                )
            ),
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )
        self.assertFalse(res_tp.passed)
        self.assertEqual(res_tp.invalid_reason, "tp_1_touched_before_send")

        # Mark Price high >= stop_loss
        res_sl = verify_selected_candidate(
            self._short_candidate(),
            settings,
            analysis_time_ms=ANALYSIS_MS,
            session=_FakeSession(
                self._default_handler(
                    mark_klines_by_symbol={
                        "SOLUSDT": [
                            [CANDLE_ALIGNED_OPEN_MS, "99.5", "102.00", "99.0", "99.6", "0", CANDLE_ALIGNED_CLOSE_MS]
                        ]
                    }
                )
            ),
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )
        self.assertFalse(res_sl.passed)
        self.assertEqual(res_sl.invalid_reason, "mark_price_sl_ambiguous_overlap")

        # Final mark price >= stop_loss
        res_final_mark = verify_selected_candidate(
            self._short_candidate(),
            settings,
            analysis_time_ms=ANALYSIS_MS,
            session=_FakeSession(self._default_handler(short_mark="102.00")),
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )
        self.assertFalse(res_final_mark.passed)
        self.assertEqual(res_final_mark.invalid_reason, "final_price_side_violation")

    def test_endpoint_failure_and_http_418_halt(self) -> None:
        settings = _make_settings()
        clock = _FakeClock()
        base_handler = self._default_handler()

        def timeout_handler(url: str, params: Optional[Dict[str, Any]], timeout: float) -> _FakeResponse:
            if url.endswith("/fapi/v1/aggTrades"):
                raise requests.Timeout("read timed out")
            return base_handler(url, params, timeout)

        res_timeout = verify_selected_candidate(
            self._long_candidate(),
            settings,
            analysis_time_ms=ANALYSIS_MS,
            session=_FakeSession(timeout_handler),
            monotonic=clock.monotonic,
            utc_now=clock.utc_now,
            sleep=clock.sleep,
        )
        self.assertFalse(res_timeout.passed)
        self.assertFalse(res_timeout.touch_verification_complete)
        self.assertIsNotNone(res_timeout.invalid_reason)
        assert res_timeout.invalid_reason is not None
        self.assertTrue(res_timeout.invalid_reason.startswith("verification_incomplete:"))

        def halt_handler(url: str, params: Optional[Dict[str, Any]], timeout: float) -> _FakeResponse:
            if url.endswith(DEPTH_ENDPOINT):
                return _FakeResponse(418, {"code": -1003, "msg": "banned"})
            return base_handler(url, params, timeout)

        with self.assertRaises(MarketDataHaltError):
            verify_selected_candidate(
                self._long_candidate(),
                settings,
                analysis_time_ms=ANALYSIS_MS,
                session=_FakeSession(halt_handler),
                monotonic=clock.monotonic,
                utc_now=clock.utc_now,
                sleep=clock.sleep,
            )


if __name__ == "__main__":
    unittest.main()

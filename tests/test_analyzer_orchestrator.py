"""End-to-end mocked tests for analyzer.orchestrator."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
from unittest import mock
import unittest
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

import main
from analyzer.orchestrator import (
    AnalysisRunResult,
    process_authorized_message,
    run_analyzer_once,
)
from analyzer.settings import AnalyzerSecrets, AnalyzerSettings
from analyzer.telegram_receiver import (
    AnalyzerStateStore,
    AuthorizedTelegramMessage,
    STATUS_DELIVERY_UNKNOWN,
    STATUS_FAILED,
    STATUS_SENT,
    TelegramConflictError,
    TelegramReceiver,
)

_REPORT_TIME_UTC = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
_SERVER_TIME_MS = int(datetime(2026, 12, 1, 10, 1, 0, tzinfo=timezone.utc).timestamp() * 1000)

_STRONGEST = ("AAAUSDT", "BBBUSDT", "CCCUSDT", "DDDUSDT", "EEEUSDT")
_WEAKEST = ("VVVUSDT", "WWWUSDT", "XXXUSDT", "YYYUSDT", "ZZZUSDT")

_READ_ONLY_BINANCE_ENDPOINTS = frozenset(
    {
        "/fapi/v1/time",
        "/fapi/v1/exchangeInfo",
        "/fapi/v1/ticker/24hr",
        "/fapi/v1/premiumIndex",
        "/fapi/v1/ticker/bookTicker",
        "/fapi/v1/klines",
        "/fapi/v1/depth",
        "/fapi/v1/aggTrades",
        "/fapi/v1/markPriceKlines",
    }
)


def _make_settings(**overrides: Any) -> AnalyzerSettings:
    defaults: Dict[str, Any] = dict(
        telegram_allowed_user_ids=(111222,),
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
        ai_messages_url="https://api.example.com/v1/messages",
        ai_model="claude-sonnet-4-5",
        ai_api_version="2023-06-01",
        ai_auth_mode="x-api-key",
        ai_max_tokens=2048,
        ai_timeout_seconds=30,
        ai_structured_output_supported=False,
        position_margin_allocation_pct=Decimal("1.5"),
        target_rr=Decimal("1.5"),
        entry_allocation_split={"entry_1": Decimal("50"), "entry_2": Decimal("50")},
        reference_margin_total_usdt=Decimal("1000"),
    )
    defaults.update(overrides)
    return AnalyzerSettings(**defaults)


def _make_secrets() -> AnalyzerSecrets:
    return AnalyzerSecrets(
        telegram_bot_token="123456:TEST_TELEGRAM_BOT_TOKEN_SECRET",
        ai_api_key="sk-ant-TEST_AI_API_KEY_SECRET",
    )


def _build_legacy_report_text() -> str:
    strongest_entries = [
        main.RankingCandidate(
            symbol=sym,
            price_change_percent=Decimal("12.5") - Decimal(idx),
            last_price=Decimal("100.0"),
            quote_volume=Decimal("50000000"),
            tick_size=Decimal("0.1"),
        )
        for idx, sym in enumerate(_STRONGEST)
    ]
    weakest_entries = [
        main.RankingCandidate(
            symbol=sym,
            price_change_percent=Decimal("-12.5") + Decimal(idx),
            last_price=Decimal("100.0"),
            quote_volume=Decimal("40000000"),
            tick_size=Decimal("0.1"),
        )
        for idx, sym in enumerate(_WEAKEST)
    ]
    ranking = main.MarketRanking(
        strongest=tuple(strongest_entries),
        weakest=tuple(weakest_entries),
    )
    return main.build_report(ranking, _REPORT_TIME_UTC)


def _make_authorized_message(update_id: int = 1001) -> AuthorizedTelegramMessage:
    return AuthorizedTelegramMessage(
        update_id=update_id,
        chat_id=999888,
        user_id=111222,
        message_id=42,
        text=_build_legacy_report_text(),
        telegram_message_time=_REPORT_TIME_UTC + timedelta(seconds=10),
        received_time=_REPORT_TIME_UTC + timedelta(seconds=15),
    )


class _FakeHttpResponse:
    def __init__(
        self,
        status_code: int,
        payload: Any,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {"Content-Type": "application/json"}
        self.text = json.dumps(payload)

    def json(self) -> Any:
        return self._payload


class _FakeBinanceSession:
    """Mocked public Binance USD-M session tracking all requested endpoints."""

    def __init__(self, *, touch_symbols: Optional[Dict[str, str]] = None) -> None:
        self.endpoints_called: List[str] = []
        self.touch_symbols = touch_symbols or {}

    def get(self, url: str, params: Any = None, timeout: Any = None) -> _FakeHttpResponse:
        path = urlparse(url).path
        self.endpoints_called.append(path)
        assert path in _READ_ONLY_BINANCE_ENDPOINTS, f"Forbidden non-readonly endpoint: {path}"
        params = params or {}
        symbol = params.get("symbol", "")

        if path == "/fapi/v1/time":
            return _FakeHttpResponse(200, {"serverTime": _SERVER_TIME_MS})

        if path == "/fapi/v1/exchangeInfo":
            symbols = ["BTCUSDT", *_STRONGEST, *_WEAKEST]
            return _FakeHttpResponse(
                200,
                {
                    "symbols": [
                        {
                            "symbol": sym,
                            "status": "TRADING",
                            "contractType": "PERPETUAL",
                            "quoteAsset": "USDT",
                            "marginAsset": "USDT",
                            "filters": [
                                {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                                {
                                    "filterType": "LOT_SIZE",
                                    "stepSize": "0.01",
                                    "minQty": "0.01",
                                    "maxQty": "10000",
                                },
                                {"filterType": "MIN_NOTIONAL", "notional": "5"},
                            ],
                        }
                        for sym in symbols
                    ]
                },
            )

        if path == "/fapi/v1/ticker/24hr":
            return _FakeHttpResponse(
                200,
                {
                    "symbol": symbol,
                    "lastPrice": "100.0",
                    "priceChangePercent": "5.0",
                    "quoteVolume": "50000000",
                },
            )

        if path == "/fapi/v1/premiumIndex":
            return _FakeHttpResponse(
                200,
                {
                    "symbol": symbol,
                    "markPrice": "100.0",
                    "lastFundingRate": "0.0001",
                },
            )

        if path == "/fapi/v1/ticker/bookTicker":
            return _FakeHttpResponse(
                200,
                {
                    "symbol": symbol,
                    "bidPrice": "99.9",
                    "bidQty": "10",
                    "askPrice": "100.1",
                    "askQty": "10",
                },
            )

        if path == "/fapi/v1/klines":
            base_open = _SERVER_TIME_MS - 120_000
            return _FakeHttpResponse(
                200,
                [
                    [base_open, "99.0", "101.0", "98.5", "100.0", "1000", base_open + 59_999, "100000"],
                    [base_open + 60_000, "100.0", "100.5", "99.5", "100.0", "500", _SERVER_TIME_MS + 30_000, "50000"],
                ],
            )

        if path == "/fapi/v1/depth":
            return _FakeHttpResponse(
                200,
                {
                    "lastUpdateId": 1,
                    "bids": [["99.9", "10"]],
                    "asks": [["100.1", "10"]],
                },
            )

        if path == "/fapi/v1/aggTrades":
            touch_mode = self.touch_symbols.get(symbol)
            trade_price = "100.0"
            if touch_mode == "long_entry_touch":
                trade_price = "98.0"
            elif touch_mode == "short_entry_touch":
                trade_price = "102.0"
            return _FakeHttpResponse(
                200,
                [
                    {
                        "a": 1,
                        "p": trade_price,
                        "q": "1.0",
                        "T": _SERVER_TIME_MS,
                    }
                ],
            )

        if path == "/fapi/v1/markPriceKlines":
            return _FakeHttpResponse(
                200,
                [
                    [
                        (_SERVER_TIME_MS // 60_000) * 60_000,
                        "100.0",
                        "100.5",
                        "99.5",
                        "100.0",
                        "0",
                        (_SERVER_TIME_MS // 60_000) * 60_000 + 59_999,
                    ]
                ],
            )

        raise AssertionError(f"Unexpected Binance endpoint: {path}")


class _FakeAISession:
    """Mocked Anthropic-compatible Messages API session."""

    def __init__(self, responses: List[Dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.calls: List[Dict[str, Any]] = []

    def post(self, url: str, headers: Any = None, json: Any = None, timeout: Any = None) -> _FakeHttpResponse:
        self.calls.append({"url": url, "headers": dict(headers or {}), "json": json, "timeout": timeout})
        if not self._responses:
            raise AssertionError("AI session called more times than expected!")
        spec = self._responses.pop(0)
        return _FakeHttpResponse(
            spec.get("status_code", 200),
            spec["payload"],
            headers=spec.get("headers"),
        )


def _ai_envelope(content_text: str) -> Dict[str, Any]:
    return {
        "status_code": 200,
        "headers": {"Content-Type": "application/json", "x-request-id": "req_test_123"},
        "payload": {
            "id": "msg_1",
            "model": "claude-sonnet-4-5",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": content_text}],
        },
    }


def _valid_long_dict(symbol: str = "AAAUSDT") -> Dict[str, Any]:
    return {
        "symbol": symbol,
        "confidence": "TINGGI",
        "entry_1": 99.0,
        "entry_2": 98.0,
        "stop_loss": 97.0,
        "take_profit": [103.0, 105.0],
        "reason": ["Momentum naik kuat dengan struktur support terjaga."],
    }


def _valid_short_dict(symbol: str = "VVVUSDT") -> Dict[str, Any]:
    return {
        "symbol": symbol,
        "confidence": "SEDANG",
        "entry_1": 101.0,
        "entry_2": 102.0,
        "stop_loss": 103.0,
        "take_profit": [97.0, 95.0],
        "reason": ["Tekanan jual dominan di bawah resistance."],
    }


class _FakeTelegramSession:
    """Mocked Telegram Bot API session recording sendMessage & getUpdates calls."""

    def __init__(
        self,
        *,
        send_exception: Optional[Exception] = None,
        get_updates_status: int = 200,
        updates: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self.sent_messages: List[Dict[str, Any]] = []
        self.chat_actions: List[Dict[str, Any]] = []
        self.post_calls: List[Dict[str, Any]] = []
        self.send_exception = send_exception
        self.get_updates_status = get_updates_status
        self.updates = updates or []
        self._next_msg_id = 500

    def get(self, url: str, params: Any = None, timeout: Any = None) -> _FakeHttpResponse:
        path = urlparse(url).path
        assert not path.endswith("/deleteWebhook"), "deleteWebhook must never be called!"
        if self.get_updates_status == 409:
            return _FakeHttpResponse(409, {"ok": False, "description": "Conflict"})
        return _FakeHttpResponse(200, {"ok": True, "result": self.updates})

    def post(self, url: str, json: Any = None, timeout: Any = None) -> _FakeHttpResponse:
        self.post_calls.append({"url": url, "json": dict(json or {})})
        if urlparse(url).path.endswith("/sendChatAction"):
            self.chat_actions.append({"url": url, "json": dict(json or {})})
            return _FakeHttpResponse(200, {"ok": True, "result": True})
        if self.send_exception is not None:
            raise self.send_exception
        self._next_msg_id += 1
        self.sent_messages.append({"url": url, "json": dict(json or {})})
        return _FakeHttpResponse(
            200,
            {"ok": True, "result": {"message_id": self._next_msg_id}},
        )


class _StepClock:
    def __init__(self, start: float = 1000.0, step: float = 0.0) -> None:
        self.value = start
        self.step = step

    def __call__(self) -> float:
        current = self.value
        self.value += self.step
        return current


class OrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = _make_settings()
        self.secrets = _make_secrets()
        self.store = AnalyzerStateStore(self.tmp_dir / "analyzer_state.json")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_receiver(self, tg_session: _FakeTelegramSession) -> TelegramReceiver:
        return TelegramReceiver(
            self.settings,
            self.secrets,
            self.store,
            session=tg_session,
            utc_now=lambda: _REPORT_TIME_UTC + timedelta(seconds=20),
        )

    def test_full_long_short_success_and_readonly_isolation(self) -> None:
        tg_session = _FakeTelegramSession()
        receiver = self._make_receiver(tg_session)
        binance_session = _FakeBinanceSession()
        ai_payload = json.dumps({"long": _valid_long_dict(), "short": _valid_short_dict()})
        ai_session = _FakeAISession([_ai_envelope(ai_payload)])

        legacy_state_path = self.tmp_dir / "state.json"
        legacy_state_path.write_text('{"binance_418_halt": false}', encoding="utf-8")
        legacy_before = legacy_state_path.read_text(encoding="utf-8")

        msg = _make_authorized_message(1001)
        result = process_authorized_message(
            msg,
            settings=self.settings,
            secrets=self.secrets,
            receiver=receiver,
            binance_session=binance_session,
            ai_session=ai_session,
            monotonic=_StepClock(100.0, 0.01),
            utc_now=lambda: _REPORT_TIME_UTC + timedelta(seconds=65),
        )

        self.assertEqual(result.status, STATUS_SENT)
        self.assertEqual(result.ai_calls_made, 1)
        self.assertEqual(result.long_symbol, "AAAUSDT")
        self.assertEqual(result.short_symbol, "VVVUSDT")
        self.assertIsNotNone(result.issuance_time)
        # Message 0 is the immediate progress notice, message 1 the signal report.
        self.assertEqual(len(tg_session.sent_messages), 2)

        notice = tg_session.sent_messages[0]["json"]
        self.assertEqual(notice["chat_id"], 999888)
        self.assertEqual(notice["reply_parameters"], {"message_id": 42})
        self.assertIn("Menganalisis laporan", notice["text"])

        sent = tg_session.sent_messages[1]["json"]
        self.assertEqual(sent["chat_id"], 999888)
        self.assertEqual(sent["reply_parameters"], {"message_id": 42})
        self.assertIn("LENGKAP · LONG & SHORT", sent["text"])
        self.assertIn("AAAUSDT", sent["text"])
        self.assertIn("VVVUSDT", sent["text"])
        self.assertIn("CATATAN RISIKO (CROSS):", sent["text"])
        self.assertNotIn(self.secrets.ai_api_key, sent["text"])
        self.assertNotIn(self.secrets.telegram_bot_token, sent["text"])

        rec = self.store.get_record(1001)
        self.assertIsNotNone(rec)
        self.assertEqual(rec.status, STATUS_SENT)
        self.assertEqual(legacy_state_path.read_text(encoding="utf-8"), legacy_before)

    def test_repair_only_call_2_and_no_third_call_when_verification_fails(self) -> None:
        tg_session = _FakeTelegramSession()
        receiver = self._make_receiver(tg_session)
        # AAAUSDT fails verification after repair, VVVUSDT passes -> partial report, NO 3rd AI call!
        binance_session = _FakeBinanceSession(touch_symbols={"AAAUSDT": "long_entry_touch"})
        bad_call1 = json.dumps({"long": _valid_long_dict(), "short": _valid_short_dict(), "extra": 1})
        fixed_call2 = json.dumps({"long": _valid_long_dict(), "short": _valid_short_dict()})
        ai_session = _FakeAISession([_ai_envelope(bad_call1), _ai_envelope(fixed_call2)])

        msg = _make_authorized_message(1002)
        result = process_authorized_message(
            msg,
            settings=self.settings,
            secrets=self.secrets,
            receiver=receiver,
            binance_session=binance_session,
            ai_session=ai_session,
            monotonic=_StepClock(100.0, 0.01),
            utc_now=lambda: _REPORT_TIME_UTC + timedelta(seconds=65),
        )

        self.assertEqual(result.status, STATUS_SENT)
        self.assertEqual(result.ai_calls_made, 2)
        self.assertIsNone(result.long_symbol)
        self.assertEqual(result.short_symbol, "VVVUSDT")
        sent_text = tg_session.sent_messages[1]["json"]["text"]
        self.assertIn("PARSIAL", sent_text)
        self.assertIn("LONG — TIDAK TERSEDIA", sent_text)
        self.assertIn("VVVUSDT", sent_text)

    def test_replacement_only_call_2_excludes_failed_symbol_and_locks_verified(self) -> None:
        tg_session = _FakeTelegramSession()
        receiver = self._make_receiver(tg_session)
        binance_session = _FakeBinanceSession(touch_symbols={"AAAUSDT": "long_entry_touch"})

        call1_payload = json.dumps({"long": _valid_long_dict("AAAUSDT"), "short": _valid_short_dict("VVVUSDT")})
        call2_payload = json.dumps({"long": _valid_long_dict("BBBUSDT"), "short": None})
        ai_session = _FakeAISession([_ai_envelope(call1_payload), _ai_envelope(call2_payload)])

        msg = _make_authorized_message(1003)
        result = process_authorized_message(
            msg,
            settings=self.settings,
            secrets=self.secrets,
            receiver=receiver,
            binance_session=binance_session,
            ai_session=ai_session,
            monotonic=_StepClock(100.0, 0.01),
            utc_now=lambda: _REPORT_TIME_UTC + timedelta(seconds=65),
        )

        self.assertEqual(result.status, STATUS_SENT)
        self.assertEqual(result.ai_calls_made, 2)
        self.assertEqual(result.long_symbol, "BBBUSDT")
        self.assertEqual(result.short_symbol, "VVVUSDT")
        call2_user_msg = ai_session.calls[1]["json"]["messages"][0]["content"]
        self.assertIn("SINGLE-DIRECTION REPLACEMENT", call2_user_msg)
        self.assertIn("AAAUSDT", call2_user_msg)

    def test_group_exhaustion_skips_replacement_call(self) -> None:
        tg_session = _FakeTelegramSession()
        receiver = self._make_receiver(tg_session)
        binance_session = _FakeBinanceSession(touch_symbols={"AAAUSDT": "long_entry_touch"})

        # Build a market_data scenario where only AAAUSDT is valid in strongest by making
        # exchangeInfo omit BBBUSDT..EEEUSDT? Even simpler: fail AAAUSDT and make BBB..EEE invalid via 400.
        orig_get = binance_session.get

        def _filtered_get(url: str, params: Any = None, timeout: Any = None) -> _FakeHttpResponse:
            if urlparse(url).path == "/fapi/v1/ticker/24hr" and (params or {}).get("symbol") in (
                "BBBUSDT",
                "CCCUSDT",
                "DDDUSDT",
                "EEEUSDT",
            ):
                return _FakeHttpResponse(400, {"code": -1121, "msg": "Invalid symbol."})
            return orig_get(url, params=params, timeout=timeout)

        binance_session.get = _filtered_get  # type: ignore[method-assign]

        call1_payload = json.dumps({"long": _valid_long_dict("AAAUSDT"), "short": _valid_short_dict("VVVUSDT")})
        ai_session = _FakeAISession([_ai_envelope(call1_payload)])

        msg = _make_authorized_message(1004)
        result = process_authorized_message(
            msg,
            settings=self.settings,
            secrets=self.secrets,
            receiver=receiver,
            binance_session=binance_session,
            ai_session=ai_session,
            monotonic=_StepClock(100.0, 0.01),
            utc_now=lambda: _REPORT_TIME_UTC + timedelta(seconds=65),
        )

        self.assertEqual(result.status, STATUS_SENT)
        self.assertEqual(result.ai_calls_made, 1)
        self.assertIsNone(result.long_symbol)
        self.assertEqual(result.short_symbol, "VVVUSDT")
        self.assertIn("seluruh simbol grup strongest sudah dicoba", tg_session.sent_messages[1]["json"]["text"])

    def test_deadline_expiry_blocks_stale_signal_and_sends_failure_notice(self) -> None:
        tg_session = _FakeTelegramSession()
        receiver = self._make_receiver(tg_session)
        binance_session = _FakeBinanceSession()
        ai_session = _FakeAISession([_ai_envelope(json.dumps({"long": _valid_long_dict(), "short": None}))])

        # Step 40s per monotonic() call so deadline (90s) expires before signal issuance.
        result = process_authorized_message(
            _make_authorized_message(1005),
            settings=self.settings,
            secrets=self.secrets,
            receiver=receiver,
            binance_session=binance_session,
            ai_session=ai_session,
            monotonic=_StepClock(100.0, 40.0),
            utc_now=lambda: _REPORT_TIME_UTC + timedelta(seconds=65),
        )

        self.assertEqual(result.status, STATUS_SENT)
        self.assertIsNone(result.issuance_time)
        self.assertEqual(len(tg_session.sent_messages), 2)
        text = tg_session.sent_messages[1]["json"]["text"]
        self.assertIn("TIDAK ADA SINYAL DITERBITKAN", text)
        self.assertIn("analysis_deadline_exceeded", text)

    def test_delivery_unknown_is_terminal_and_never_replayed(self) -> None:
        tg_session = _FakeTelegramSession(
            send_exception=requests.exceptions.ReadTimeout("read timed out")
        )
        receiver = self._make_receiver(tg_session)
        binance_session = _FakeBinanceSession()
        ai_payload = json.dumps({"long": _valid_long_dict(), "short": _valid_short_dict()})
        ai_session = _FakeAISession([_ai_envelope(ai_payload)])

        msg = _make_authorized_message(1006)
        first = process_authorized_message(
            msg,
            settings=self.settings,
            secrets=self.secrets,
            receiver=receiver,
            binance_session=binance_session,
            ai_session=ai_session,
            monotonic=_StepClock(100.0, 0.01),
            utc_now=lambda: _REPORT_TIME_UTC + timedelta(seconds=65),
        )

        self.assertEqual(first.status, STATUS_DELIVERY_UNKNOWN)
        self.assertEqual(self.store.get_record(1006).status, STATUS_DELIVERY_UNKNOWN)

        # Replay attempt must skip without calling Binance, AI, or Telegram again.
        tg_session.send_exception = None
        second = process_authorized_message(
            msg,
            settings=self.settings,
            secrets=self.secrets,
            receiver=receiver,
            binance_session=binance_session,
            ai_session=ai_session,
            monotonic=_StepClock(200.0, 0.01),
            utc_now=lambda: _REPORT_TIME_UTC + timedelta(seconds=70),
        )
        self.assertEqual(second.status, "SKIPPED")
        self.assertEqual(second.ai_calls_made, 0)
        self.assertEqual(len(tg_session.sent_messages), 0)

    def test_progress_notice_and_typing_indicator_precede_the_report(self) -> None:
        tg_session = _FakeTelegramSession()
        receiver = self._make_receiver(tg_session)
        binance_session = _FakeBinanceSession()
        ai_payload = json.dumps({"long": _valid_long_dict(), "short": _valid_short_dict()})
        ai_session = _FakeAISession([_ai_envelope(ai_payload)])

        result = process_authorized_message(
            _make_authorized_message(1007),
            settings=self.settings,
            secrets=self.secrets,
            receiver=receiver,
            binance_session=binance_session,
            ai_session=ai_session,
            monotonic=_StepClock(100.0, 0.01),
            utc_now=lambda: _REPORT_TIME_UTC + timedelta(seconds=65),
        )

        self.assertEqual(result.status, STATUS_SENT)
        # The notice is sent before the report and carries the reply anchor.
        self.assertEqual(len(tg_session.sent_messages), 2)
        notice_text = tg_session.sent_messages[0]["json"]["text"]
        self.assertIn("Menganalisis laporan", notice_text)
        self.assertIn("Tahap:", notice_text)
        self.assertEqual(tg_session.sent_messages[0]["json"]["reply_parameters"], {"message_id": 42})

        # The typing indicator is posted to the same chat.
        self.assertGreaterEqual(len(tg_session.chat_actions), 1)
        action = tg_session.chat_actions[0]["json"]
        self.assertEqual(action["chat_id"], 999888)
        self.assertEqual(action["action"], "typing")

        # The indicator stops before the report is delivered, so no stray
        # typing action lands after the answer.
        report_index = next(
            index
            for index, call in enumerate(tg_session.post_calls)
            if call["url"].endswith("/sendMessage")
            and "SCALPING FUTURES" in call["json"]["text"]
        )
        action_indices = [
            index
            for index, call in enumerate(tg_session.post_calls)
            if call["url"].endswith("/sendChatAction")
        ]
        self.assertTrue(action_indices)
        self.assertLess(max(action_indices), report_index)

        # The courtesy notice never owns the terminal state.
        rec = self.store.get_record(1007)
        self.assertIsNotNone(rec)
        self.assertEqual(rec.status, STATUS_SENT)

    def test_typing_indicator_failure_never_breaks_the_analysis(self) -> None:
        tg_session = _FakeTelegramSession()
        original_post = tg_session.post

        def _post(url: str, json: Any = None, timeout: Any = None) -> _FakeHttpResponse:
            if urlparse(url).path.endswith("/sendChatAction"):
                raise requests.exceptions.ConnectionError("chat action unavailable")
            return original_post(url, json=json, timeout=timeout)

        tg_session.post = _post  # type: ignore[method-assign]
        receiver = self._make_receiver(tg_session)
        binance_session = _FakeBinanceSession()
        ai_payload = json.dumps({"long": _valid_long_dict(), "short": _valid_short_dict()})
        ai_session = _FakeAISession([_ai_envelope(ai_payload)])

        result = process_authorized_message(
            _make_authorized_message(1008),
            settings=self.settings,
            secrets=self.secrets,
            receiver=receiver,
            binance_session=binance_session,
            ai_session=ai_session,
            monotonic=_StepClock(100.0, 0.01),
            utc_now=lambda: _REPORT_TIME_UTC + timedelta(seconds=65),
        )

        self.assertEqual(result.status, STATUS_SENT)
        self.assertEqual(self.store.get_record(1008).status, STATUS_SENT)

    def test_receiver_coexistence_409_conflict_halts_cleanly(self) -> None:
        tg_session = _FakeTelegramSession(get_updates_status=409)
        with mock.patch(
            "analyzer.orchestrator.receiver_lock_path",
            return_value=self.tmp_dir / "receiver.lock",
        ):
            with self.assertRaises(TelegramConflictError):
                run_analyzer_once(
                    settings=self.settings,
                    secrets=self.secrets,
                    store=self.store,
                    telegram_session=tg_session,
                    binance_session=_FakeBinanceSession(),
                    ai_session=_FakeAISession([]),
                )

    def test_run_analyzer_once_uses_default_loaders_when_omitted(self) -> None:
        from analyzer.orchestrator import run_analyzer_cli

        with mock.patch(
            "analyzer.orchestrator.load_default_analyzer_settings",
            side_effect=main.ConfigurationError("missing analyzer config"),
        ) as mocked_settings:
            exit_code = run_analyzer_cli()
        mocked_settings.assert_called_once_with()
        self.assertEqual(exit_code, main.EXIT_CODE_INVALID_CONFIGURATION)


if __name__ == "__main__":
    unittest.main()

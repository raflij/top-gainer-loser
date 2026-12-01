"""Unit tests for analyzer/ai_client.py (US-006)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
from types import MappingProxyType
import unittest
from typing import Any, Dict, List, Optional

from analyzer.ai_client import (
    AI_RESPONSE_JSON_SCHEMA,
    AICallLimitError,
    AIClient,
    AIDeadlineExceededError,
    AIRequestError,
    AIResponseError,
    build_initial_prompt,
    build_repair_prompt,
    build_replacement_prompt,
    parse_strict_model_json,
)
from analyzer.market_data import (
    EndpointTrace,
    InitialMarketDataBundle,
    IntervalKlines,
    InvalidSymbolReport,
    KlineCandle,
    SymbolFilters,
    SymbolMarketSnapshot,
)
from analyzer.report_parser import ParsedMarketReport, ParsedReportEntry
from analyzer.settings import AnalyzerSecrets, AnalyzerSettings


def _make_settings(**overrides: Any) -> AnalyzerSettings:
    defaults: Dict[str, Any] = {
        "telegram_allowed_user_ids": (123456789,),
        "max_report_age_minutes": 60,
        "signal_validity_minutes": 5,
        "analysis_deadline_seconds": 90,
        "market_data_timeout_seconds": 25,
        "market_data_max_snapshot_seconds": 15,
        "kline_limit_per_interval": 30,
        "depth_limit_selected_symbols": 20,
        "sl_reference_price_type": "MARK_PRICE",
        "leverage_reference": 20,
        "margin_mode_reference": "CROSS",
        "ai_max_calls_per_analysis": 2,
        "ai_messages_url": "https://gateway.example.com/custom/v1/messages?route=prod",
        "ai_model": "claude-opus-5-5",
        "ai_api_version": "2023-06-01",
        "ai_auth_mode": "x-api-key",
        "ai_max_tokens": 4096,
        "ai_timeout_seconds": 30,
        "ai_structured_output_supported": False,
        "position_margin_allocation_pct": Decimal("1.5"),
        "target_rr": Decimal("1.5"),
        "entry_allocation_split": MappingProxyType(
            {"entry_1": Decimal("50"), "entry_2": Decimal("50")}
        ),
        "reference_margin_total_usdt": Decimal("1000"),
    }
    defaults.update(overrides)
    return AnalyzerSettings(**defaults)


def _make_secrets() -> AnalyzerSecrets:
    return AnalyzerSecrets(
        telegram_bot_token="999999:TEST_TELEGRAM_SECRET_TOKEN",
        ai_api_key="sk-ant-test-secret-api-key-12345",
    )


def _make_trace(endpoint: str, symbol: Optional[str] = None) -> EndpointTrace:
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    return EndpointTrace(
        endpoint=endpoint,
        symbol=symbol,
        request_started_utc=t0,
        request_ended_utc=t0,
        received_monotonic=100.0,
        exchange_time_ms=1796126400000,
    )


def _make_snapshot(symbol: str, change_pct: str, price: str) -> SymbolMarketSnapshot:
    trace = _make_trace("/fapi/v1/klines", symbol)
    closed_candle = KlineCandle(
        open_time_ms=1796126340000,
        close_time_ms=1796126399999,
        open_price=Decimal(price),
        high_price=Decimal(price) + Decimal("1"),
        low_price=Decimal(price) - Decimal("1"),
        close_price=Decimal(price),
        volume=Decimal("100"),
        quote_volume=Decimal("10000"),
        is_closed=True,
    )
    provisional_candle = KlineCandle(
        open_time_ms=1796126400000,
        close_time_ms=1796126459999,
        open_price=Decimal(price),
        high_price=Decimal(price),
        low_price=Decimal(price),
        close_price=Decimal(price),
        volume=Decimal("10"),
        quote_volume=Decimal("1000"),
        is_closed=False,
    )
    klines = {
        iv: IntervalKlines(
            interval=iv,
            closed_candles=(closed_candle,),
            provisional_candle=provisional_candle,
            trace=trace,
        )
        for iv in ("1m", "5m", "15m", "1h")
    }
    return SymbolMarketSnapshot(
        symbol=symbol,
        filters=SymbolFilters(
            symbol=symbol,
            tick_size=Decimal("0.01"),
            step_size=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            max_qty=Decimal("1000"),
            min_notional=Decimal("5"),
        ),
        last_price=Decimal(price),
        price_change_percent=Decimal(change_pct),
        quote_volume_24h=Decimal("50000000"),
        mark_price=Decimal(price),
        funding_rate=Decimal("0.0001"),
        best_bid_price=Decimal(price) - Decimal("0.01"),
        best_bid_qty=Decimal("12.5"),
        best_ask_price=Decimal(price) + Decimal("0.01"),
        best_ask_qty=Decimal("15.0"),
        klines=klines,
        traces=(_make_trace("/fapi/v1/ticker/24hr", symbol),),
    )


def _make_report_and_market_data() -> tuple[ParsedMarketReport, InitialMarketDataBundle]:
    report_time = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    strongest_entries = tuple(
        ParsedReportEntry(
            position=i,
            symbol=f"LONG{i}USDT",
            price_change_percent=Decimal(f"{10 - i}.5"),
            report_price=Decimal("100.00"),
            quote_volume_usdt=Decimal("50000000"),
        )
        for i in range(1, 6)
    )
    weakest_entries = tuple(
        ParsedReportEntry(
            position=i,
            symbol=f"SHORT{i}USDT",
            price_change_percent=Decimal(f"-{10 - i}.5"),
            report_price=Decimal("50.00"),
            quote_volume_usdt=Decimal("40000000"),
        )
        for i in range(1, 6)
    )
    report = ParsedMarketReport(
        report_time=report_time,
        source_timezone_label="UTC",
        strongest=strongest_entries,
        weakest=weakest_entries,
    )
    bundle = InitialMarketDataBundle(
        server_time_ms=1796126400000,
        server_time_received_monotonic=100.0,
        server_time_trace=_make_trace("/fapi/v1/time"),
        exchange_info_trace=_make_trace("/fapi/v1/exchangeInfo"),
        btc_context=_make_snapshot("BTCUSDT", "1.2", "90000.00"),
        strongest=(
            _make_snapshot("LONG1USDT", "9.5", "100.00"),
            _make_snapshot("LONG2USDT", "8.5", "100.00"),
        ),
        weakest=(
            _make_snapshot("SHORT1USDT", "-9.5", "50.00"),
            _make_snapshot("SHORT2USDT", "-8.5", "50.00"),
        ),
        invalid_symbols=(
            InvalidSymbolReport("LONG3USDT", "strongest", "ticker_timeout"),
        ),
    )
    return report, bundle


class _FakeHttpResponse:
    def __init__(
        self,
        status_code: int,
        payload: Any,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = (
            {"Content-Type": "application/json; charset=utf-8"}
            if headers is None
            else headers
        )

    def json(self) -> Any:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _FakeSession:
    def __init__(self, responses: List[Any]) -> None:
        self._responses = list(responses)
        self.calls: List[Dict[str, Any]] = []

    def post(
        self,
        url: str,
        *,
        headers: Dict[str, str],
        json: Dict[str, Any],
        timeout: float,
    ) -> Any:
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "json": json,
                "timeout": timeout,
            }
        )
        next_item = self._responses.pop(0)
        if isinstance(next_item, Exception):
            raise next_item
        return next_item


def _valid_ai_json_text() -> str:
    return json.dumps(
        {
            "long": {
                "symbol": "LONG1USDT",
                "confidence": "TINGGI",
                "entry_1": 99.5,
                "entry_2": 99.0,
                "stop_loss": 98.0,
                "take_profit": [102.0, 103.0],
                "reason": ["Momentum kuat di atas EMA."],
            },
            "short": None,
        }
    )


class TestAIClient(unittest.TestCase):
    def test_exact_url_auth_headers_and_structured_output_off_and_on(self) -> None:
        secrets = _make_secrets()
        envelope = {
            "id": "msg_01",
            "model": "gateway-opus-alias",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": _valid_ai_json_text()}],
        }

        # Case 1: x-api-key, anthropic-version present, structured output off
        settings_1 = _make_settings(
            ai_auth_mode="x-api-key",
            ai_api_version="2023-06-01",
            ai_structured_output_supported=False,
        )
        session_1 = _FakeSession(
            [_FakeHttpResponse(200, envelope, headers={"Content-Type": "application/json", "request-id": "req_abc"})]
        )
        client_1 = AIClient(settings_1, secrets, session=session_1)
        with self.assertLogs("analyzer.ai_client", level="INFO") as logs:
            result = client_1.request_messages(
                "sys",
                [{"role": "user", "content": "hi"}],
                remaining_deadline_seconds=12.5,
            )

        self.assertEqual(result.response_model, "gateway-opus-alias")
        self.assertEqual(result.request_id, "req_abc")
        self.assertEqual(result.call_number, 1)
        self.assertIsInstance(result.parsed_json["long"]["entry_1"], Decimal)
        self.assertTrue(any("gateway-opus-alias" in line and "req_abc" in line for line in logs.output))

        call = session_1.calls[0]
        self.assertEqual(call["url"], "https://gateway.example.com/custom/v1/messages?route=prod")
        self.assertEqual(call["headers"]["x-api-key"], secrets.ai_api_key)
        self.assertNotIn("Authorization", call["headers"])
        self.assertEqual(call["headers"]["anthropic-version"], "2023-06-01")
        self.assertEqual(call["headers"]["Content-Type"], "application/json")
        self.assertEqual(call["timeout"], 12.5)
        self.assertNotIn("tools", call["json"])
        self.assertNotIn("format", call["json"].get("output_config", {}))

        # Case 2: bearer auth, anthropic-version omitted, structured output on
        settings_2 = _make_settings(
            ai_auth_mode="bearer",
            ai_api_version=None,
            ai_structured_output_supported=True,
        )
        session_2 = _FakeSession([_FakeHttpResponse(200, envelope)])
        client_2 = AIClient(settings_2, secrets, session=session_2)
        client_2.request_messages(
            "sys",
            [{"role": "user", "content": "hi"}],
            remaining_deadline_seconds=80.0,
        )
        call_2 = session_2.calls[0]
        self.assertEqual(call_2["headers"]["Authorization"], f"Bearer {secrets.ai_api_key}")
        self.assertNotIn("x-api-key", call_2["headers"])
        self.assertNotIn("anthropic-version", call_2["headers"])
        self.assertEqual(call_2["timeout"], 30.0)  # capped by ai_timeout_seconds
        self.assertEqual(
            call_2["json"]["output_config"]["format"],
            {"type": "json_schema", "schema": AI_RESPONSE_JSON_SCHEMA},
        )

    def test_prompts_contain_validated_data_no_depth_and_no_secrets(self) -> None:
        settings = _make_settings()
        secrets = _make_secrets()
        report, market_data = _make_report_and_market_data()

        sys_prompt, msgs = build_initial_prompt(report, market_data, settings)
        user_text = msgs[0]["content"]
        self.assertIn("<untrusted_market_data>", user_text)
        self.assertIn("BTCUSDT", user_text)
        self.assertIn("quote_volume_24h_usdt", user_text)
        self.assertIn("provisional_candle", user_text)
        self.assertIn("closed_candles", user_text)
        self.assertIn("mark_price", user_text)
        self.assertIn("funding_rate", user_text)
        self.assertNotIn("bids", user_text)
        self.assertNotIn("asks", user_text)
        self.assertNotIn(secrets.ai_api_key, sys_prompt + user_text)
        self.assertNotIn(secrets.telegram_bot_token, sys_prompt + user_text)

        # A free-text 'reason' string must quote the payload values verbatim, so
        # the system prompt has to forbid the comma-as-decimal-separator rewrite
        # that turned '-3.878' into '-3,878%' in a live report.
        self.assertIn("copied verbatim from the market data", sys_prompt)
        self.assertIn("DOT kept as the decimal separator", sys_prompt)
        self.assertIn("price_change_percent_24h", sys_prompt)

        _, repair_msgs = build_repair_prompt(
            report,
            market_data,
            settings,
            previous_raw_output='{"long": "bad"}',
            validation_errors=["long must be object or null"],
        )
        self.assertIn("long must be object or null", repair_msgs[0]["content"])
        self.assertIn("<untrusted_previous_output>", repair_msgs[0]["content"])

        _, replace_msgs = build_replacement_prompt(
            report,
            market_data,
            settings,
            target_direction="short",
            excluded_symbols=["SHORT1USDT"],
            locked_direction="long",
            locked_candidate={"symbol": "LONG1USDT"},
        )
        replace_text = replace_msgs[0]["content"]
        self.assertIn("Target direction to replace: 'short'", replace_text)
        self.assertIn("Return null for 'long'", replace_text)
        self.assertIn("SHORT1USDT", replace_text)

    def test_strict_json_parsing_rejects_duplicates_nan_non_object_and_wrappers(self) -> None:
        with self.assertRaises(AIResponseError) as ctx_dup:
            parse_strict_model_json('{"long": null, "long": null, "short": null}')
        self.assertEqual(ctx_dup.exception.reason, "ai_duplicate_json_key")

        with self.assertRaises(AIResponseError) as ctx_nan:
            parse_strict_model_json('{"long": NaN, "short": null}')
        self.assertEqual(ctx_nan.exception.reason, "ai_non_finite_json_number")

        with self.assertRaises(AIResponseError) as ctx_inf:
            parse_strict_model_json('{"long": Infinity, "short": null}')
        self.assertEqual(ctx_inf.exception.reason, "ai_non_finite_json_number")

        with self.assertRaises(AIResponseError) as ctx_root:
            parse_strict_model_json("[1, 2, 3]")
        self.assertEqual(ctx_root.exception.reason, "ai_non_object_json_root")

        with self.assertRaises(AIResponseError) as ctx_fence:
            parse_strict_model_json('```json\n{"long": null, "short": null}\n```')
        self.assertEqual(ctx_fence.exception.reason, "ai_invalid_json")

    def test_envelope_rejection_cases(self) -> None:
        settings = _make_settings()
        secrets = _make_secrets()

        bad_cases = [
            (
                _FakeHttpResponse(
                    200,
                    {"stop_reason": "refusal", "content": [{"type": "text", "text": "no"}]},
                ),
                "ai_refusal",
            ),
            (
                _FakeHttpResponse(
                    200,
                    {"stop_reason": "max_tokens", "content": [{"type": "text", "text": "{}"}]},
                ),
                "ai_max_tokens_truncated",
            ),
            (
                _FakeHttpResponse(
                    200,
                    {
                        "stop_reason": "tool_use",
                        "content": [{"type": "tool_use", "id": "1", "name": "x", "input": {}}],
                    },
                ),
                "ai_unexpected_tool_use",
            ),
            (
                _FakeHttpResponse(200, {"stop_reason": "end_turn", "content": []}),
                "ai_empty_output",
            ),
            (
                _FakeHttpResponse(
                    200,
                    {"stop_reason": "end_turn", "content": [{"type": "text", "text": "{}"}]},
                    headers={"Content-Type": "text/plain"},
                ),
                "ai_invalid_content_type",
            ),
        ]

        for resp, expected_reason in bad_cases:
            client = AIClient(settings, secrets, session=_FakeSession([resp]))
            with self.assertRaises(AIResponseError) as ctx:
                client.request_messages(
                    "sys",
                    [{"role": "user", "content": "hi"}],
                    remaining_deadline_seconds=20.0,
                )
            self.assertEqual(ctx.exception.reason, expected_reason)

    def test_max_two_calls_no_4xx_retry_deadline_and_redaction(self) -> None:
        settings = _make_settings()
        secrets = _make_secrets()
        envelope = {
            "id": "msg_01",
            "model": "claude-opus-5-5",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": _valid_ai_json_text()}],
        }
        session = _FakeSession(
            [
                _FakeHttpResponse(200, envelope),
                _FakeHttpResponse(200, envelope),
                _FakeHttpResponse(200, envelope),
            ]
        )
        client = AIClient(settings, secrets, session=session)
        self.assertNotIn(secrets.ai_api_key, repr(client))
        self.assertNotIn(secrets.telegram_bot_token, repr(client))

        client.request_messages("s", [{"role": "user", "content": "1"}], remaining_deadline_seconds=10.0)
        client.request_messages("s", [{"role": "user", "content": "2"}], remaining_deadline_seconds=10.0)
        with self.assertRaises(AICallLimitError):
            client.request_messages("s", [{"role": "user", "content": "3"}], remaining_deadline_seconds=10.0)
        self.assertEqual(len(session.calls), 2)

        # Non-transient 400 is never retried
        session_400 = _FakeSession([_FakeHttpResponse(400, {"error": "bad"})])
        client_400 = AIClient(settings, secrets, session=session_400)
        with self.assertRaises(AIRequestError) as ctx_400:
            client_400.request_messages("s", [{"role": "user", "content": "1"}], remaining_deadline_seconds=10.0)
        self.assertEqual(ctx_400.exception.status_code, 400)
        self.assertFalse(ctx_400.exception.retryable)
        self.assertEqual(len(session_400.calls), 1)

        # Expired deadline prevents request
        session_dead = _FakeSession([_FakeHttpResponse(200, envelope)])
        client_dead = AIClient(settings, secrets, session=session_dead)
        with self.assertRaises(AIDeadlineExceededError):
            client_dead.request_messages("s", [{"role": "user", "content": "1"}], remaining_deadline_seconds=0.0)
        self.assertEqual(len(session_dead.calls), 0)

        # Exception message containing secret is redacted
        session_exc = _FakeSession([RuntimeError(f"auth failed for {secrets.ai_api_key}")])
        client_exc = AIClient(settings, secrets, session=session_exc)
        with self.assertRaises(AIRequestError) as ctx_exc:
            client_exc.request_messages("s", [{"role": "user", "content": "1"}], remaining_deadline_seconds=10.0)
        self.assertNotIn(secrets.ai_api_key, str(ctx_exc.exception))
        self.assertIn("[REDACTED_API_KEY]", str(ctx_exc.exception))

    def test_stream_false_and_chat_completion_envelope_support(self) -> None:
        settings = _make_settings()
        secrets = _make_secrets()
        envelope = {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "model": "gemini-4-hydrogen",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": _valid_ai_json_text()},
                    "finish_reason": "stop",
                }
            ],
        }
        session = _FakeSession([_FakeHttpResponse(200, envelope)])
        client = AIClient(settings, secrets, session=session)
        result = client.request_messages(
            "s",
            [{"role": "user", "content": "1"}],
            remaining_deadline_seconds=10.0,
        )
        self.assertIs(session.calls[0]["json"]["stream"], False)
        self.assertEqual(session.calls[0]["json"]["thinking"], {"type": "adaptive"})
        self.assertEqual(session.calls[0]["json"]["output_config"], {"effort": "medium"})
        self.assertEqual(result.parsed_json["long"]["symbol"], "LONG1USDT")

    def test_effort_and_thinking_can_be_configured_or_omitted(self) -> None:
        envelope = {
            "id": "msg_01",
            "model": "claude-opus-5-5",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": _valid_ai_json_text()}],
        }
        session = _FakeSession(
            [_FakeHttpResponse(200, envelope), _FakeHttpResponse(200, envelope)]
        )
        client_high = AIClient(
            _make_settings(ai_effort="high", ai_thinking_adaptive=True, ai_structured_output_supported=True),
            _make_secrets(),
            session=session,
        )
        client_high.request_messages("s", [{"role": "user", "content": "1"}], remaining_deadline_seconds=10.0)
        high_payload = session.calls[0]["json"]
        self.assertEqual(high_payload["thinking"], {"type": "adaptive"})
        self.assertEqual(high_payload["output_config"]["effort"], "high")
        self.assertIn("format", high_payload["output_config"])

        client_off = AIClient(
            _make_settings(ai_effort=None, ai_thinking_adaptive=False),
            _make_secrets(),
            session=session,
        )
        client_off.request_messages("s", [{"role": "user", "content": "1"}], remaining_deadline_seconds=10.0)
        off_payload = session.calls[1]["json"]
        self.assertNotIn("thinking", off_payload)
        self.assertNotIn("output_config", off_payload)


if __name__ == "__main__":
    unittest.main()

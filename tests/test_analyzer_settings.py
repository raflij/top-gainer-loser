import json
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

import main
from analyzer.settings import (
    AnalyzerSecretRedactor,
    DEFAULT_AI_API_VERSION,
    DEFAULT_AI_MAX_TOKENS,
    DEFAULT_AI_EFFORT,
    DEFAULT_AI_STRUCTURED_OUTPUT_SUPPORTED,
    DEFAULT_AI_TIMEOUT_SECONDS,
    DEFAULT_ANALYSIS_DEADLINE_SECONDS,
    DEFAULT_DEPTH_LIMIT_SELECTED_SYMBOLS,
    DEFAULT_ENTRY_ALLOCATION_SPLIT,
    DEFAULT_KLINE_LIMIT_PER_INTERVAL,
    DEFAULT_MARKET_DATA_MAX_SNAPSHOT_SECONDS,
    DEFAULT_MARKET_DATA_TIMEOUT_SECONDS,
    DEFAULT_MAX_REPORT_AGE_MINUTES,
    DEFAULT_SIGNAL_VALIDITY_MINUTES,
    DEFAULT_TARGET_RR,
    LOCKED_AI_MAX_CALLS_PER_ANALYSIS,
    LOCKED_LEVERAGE_REFERENCE,
    LOCKED_MARGIN_MODE_REFERENCE,
    LOCKED_SL_REFERENCE_PRICE_TYPE,
    load_analyzer_secrets,
    load_analyzer_settings,
    sanitize_analyzer_exception,
)


def _minimal_valid_settings() -> dict:
    return {
        "telegram_allowed_user_ids": [123456789],
        "ai_messages_url": "https://api.example.com/v1/messages/",
        "ai_model": "claude-sonnet-4-5",
        "ai_auth_mode": "x-api-key",
        "position_margin_allocation_pct": "1.5",
    }


def _write_json(directory: Path, filename: str, payload: object) -> Path:
    target = directory / filename
    target.write_text(json.dumps(payload), encoding="utf-8")
    return target


class AnalyzerSettingsTests(unittest.TestCase):
    def test_valid_defaults_and_verbatim_url_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(Path(tmp), "settings.json", _minimal_valid_settings())
            settings = load_analyzer_settings(path)

        self.assertEqual(settings.telegram_allowed_user_ids, (123456789,))
        self.assertEqual(settings.max_report_age_minutes, DEFAULT_MAX_REPORT_AGE_MINUTES)
        self.assertEqual(settings.signal_validity_minutes, DEFAULT_SIGNAL_VALIDITY_MINUTES)
        self.assertEqual(settings.analysis_deadline_seconds, DEFAULT_ANALYSIS_DEADLINE_SECONDS)
        self.assertEqual(
            settings.market_data_timeout_seconds, DEFAULT_MARKET_DATA_TIMEOUT_SECONDS
        )
        self.assertEqual(
            settings.market_data_max_snapshot_seconds,
            DEFAULT_MARKET_DATA_MAX_SNAPSHOT_SECONDS,
        )
        self.assertEqual(settings.kline_limit_per_interval, DEFAULT_KLINE_LIMIT_PER_INTERVAL)
        self.assertEqual(
            settings.depth_limit_selected_symbols, DEFAULT_DEPTH_LIMIT_SELECTED_SYMBOLS
        )
        self.assertEqual(settings.sl_reference_price_type, LOCKED_SL_REFERENCE_PRICE_TYPE)
        self.assertEqual(settings.leverage_reference, LOCKED_LEVERAGE_REFERENCE)
        self.assertEqual(settings.margin_mode_reference, LOCKED_MARGIN_MODE_REFERENCE)
        self.assertEqual(settings.ai_max_calls_per_analysis, LOCKED_AI_MAX_CALLS_PER_ANALYSIS)
        self.assertEqual(settings.ai_messages_url, "https://api.example.com/v1/messages/")
        self.assertEqual(settings.ai_model, "claude-sonnet-4-5")
        self.assertEqual(settings.ai_api_version, DEFAULT_AI_API_VERSION)
        self.assertEqual(settings.ai_auth_mode, "x-api-key")
        self.assertEqual(settings.ai_max_tokens, DEFAULT_AI_MAX_TOKENS)
        self.assertEqual(settings.ai_timeout_seconds, DEFAULT_AI_TIMEOUT_SECONDS)
        self.assertIs(
            settings.ai_structured_output_supported, DEFAULT_AI_STRUCTURED_OUTPUT_SUPPORTED
        )
        self.assertEqual(settings.position_margin_allocation_pct, Decimal("1.5"))
        self.assertEqual(settings.target_rr, DEFAULT_TARGET_RR)
        self.assertEqual(
            dict(settings.entry_allocation_split), dict(DEFAULT_ENTRY_ALLOCATION_SPLIT)
        )
        self.assertIsNone(settings.reference_margin_total_usdt)

    def test_supports_nested_analyzer_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(
                Path(tmp),
                "settings.json",
                {"check_interval_minutes": 60, "analyzer": _minimal_valid_settings()},
            )
            settings = load_analyzer_settings(path)
        self.assertEqual(settings.ai_model, "claude-sonnet-4-5")

    def test_bool_rejected_where_integer_expected(self) -> None:
        int_fields = [
            ("telegram_allowed_user_ids", [True]),
            ("max_report_age_minutes", True),
            ("signal_validity_minutes", False),
            ("analysis_deadline_seconds", True),
            ("market_data_timeout_seconds", True),
            ("market_data_max_snapshot_seconds", True),
            ("kline_limit_per_interval", True),
            ("depth_limit_selected_symbols", True),
            ("leverage_reference", True),
            ("ai_max_calls_per_analysis", True),
            ("ai_max_tokens", True),
            ("ai_timeout_seconds", True),
        ]
        for key, bad_val in int_fields:
            with self.subTest(key=key):
                doc = _minimal_valid_settings()
                doc[key] = bad_val
                with tempfile.TemporaryDirectory() as tmp:
                    path = _write_json(Path(tmp), "settings.json", doc)
                    with self.assertRaises(main.ConfigurationError):
                        load_analyzer_settings(path)

    def test_allowed_user_ids_validation(self) -> None:
        for bad in ([], [0], [-5], [100, 100], "123", [1.5]):
            with self.subTest(bad=bad):
                doc = _minimal_valid_settings()
                doc["telegram_allowed_user_ids"] = bad
                with tempfile.TemporaryDirectory() as tmp:
                    path = _write_json(Path(tmp), "settings.json", doc)
                    with self.assertRaises(main.ConfigurationError):
                        load_analyzer_settings(path)

    def test_decimal_string_parsing_and_float_int_bool_rejection(self) -> None:
        decimal_fields = [
            "position_margin_allocation_pct",
            "target_rr",
            "reference_margin_total_usdt",
        ]
        for key in decimal_fields:
            for bad in (1.5, 1, True, False, "", "NaN", "Infinity"):
                with self.subTest(key=key, bad=bad):
                    doc = _minimal_valid_settings()
                    doc[key] = bad
                    with tempfile.TemporaryDirectory() as tmp:
                        path = _write_json(Path(tmp), "settings.json", doc)
                        with self.assertRaises(main.ConfigurationError):
                            load_analyzer_settings(path)

        # Split float/int/bool rejection and sum != 100
        for bad_split in (
            {"entry_1": 50, "entry_2": "50"},
            {"entry_1": 50.0, "entry_2": "50"},
            {"entry_1": True, "entry_2": "50"},
            {"entry_1": "60", "entry_2": "60"},
            {"entry_1": "0", "entry_2": "100"},
            {"entry_1": "50"},
        ):
            with self.subTest(bad_split=bad_split):
                doc = _minimal_valid_settings()
                doc["entry_allocation_split"] = bad_split
                with tempfile.TemporaryDirectory() as tmp:
                    path = _write_json(Path(tmp), "settings.json", doc)
                    with self.assertRaises(main.ConfigurationError):
                        load_analyzer_settings(path)

    def test_allocation_and_target_rr_bounds(self) -> None:
        for bad_alloc in ("0.99", "2.01", "-1.0"):
            doc = _minimal_valid_settings()
            doc["position_margin_allocation_pct"] = bad_alloc
            with tempfile.TemporaryDirectory() as tmp:
                path = _write_json(Path(tmp), "settings.json", doc)
                with self.assertRaises(main.ConfigurationError):
                    load_analyzer_settings(path)

        for good_alloc in ("1.0", "2.0"):
            doc = _minimal_valid_settings()
            doc["position_margin_allocation_pct"] = good_alloc
            with tempfile.TemporaryDirectory() as tmp:
                path = _write_json(Path(tmp), "settings.json", doc)
                settings = load_analyzer_settings(path)
                self.assertEqual(settings.position_margin_allocation_pct, Decimal(good_alloc))

        doc = _minimal_valid_settings()
        doc["target_rr"] = "0"
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(Path(tmp), "settings.json", doc)
            with self.assertRaises(main.ConfigurationError):
                load_analyzer_settings(path)

    def test_optional_reference_margin_total_usdt(self) -> None:
        doc = _minimal_valid_settings()
        doc["reference_margin_total_usdt"] = None
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(Path(tmp), "settings.json", doc)
            self.assertIsNone(load_analyzer_settings(path).reference_margin_total_usdt)

        doc["reference_margin_total_usdt"] = "1000.50"
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(Path(tmp), "settings.json", doc)
            self.assertEqual(
                load_analyzer_settings(path).reference_margin_total_usdt, Decimal("1000.50")
            )

        doc["reference_margin_total_usdt"] = "0"
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(Path(tmp), "settings.json", doc)
            with self.assertRaises(main.ConfigurationError):
                load_analyzer_settings(path)

    def test_cross_timeout_bounds(self) -> None:
        doc = _minimal_valid_settings()
        doc["analysis_deadline_seconds"] = 20
        doc["market_data_timeout_seconds"] = 21
        doc["ai_timeout_seconds"] = 10
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(Path(tmp), "settings.json", doc)
            with self.assertRaises(main.ConfigurationError):
                load_analyzer_settings(path)

        doc = _minimal_valid_settings()
        doc["analysis_deadline_seconds"] = 20
        doc["market_data_timeout_seconds"] = 10
        doc["ai_timeout_seconds"] = 21
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(Path(tmp), "settings.json", doc)
            with self.assertRaises(main.ConfigurationError):
                load_analyzer_settings(path)

    def test_locked_invariants(self) -> None:
        invariants = [
            ("sl_reference_price_type", "LAST_PRICE"),
            ("leverage_reference", 10),
            ("margin_mode_reference", "ISOLATED"),
            ("ai_max_calls_per_analysis", 3),
        ]
        for key, bad_val in invariants:
            with self.subTest(key=key):
                doc = _minimal_valid_settings()
                doc[key] = bad_val
                with tempfile.TemporaryDirectory() as tmp:
                    path = _write_json(Path(tmp), "settings.json", doc)
                    with self.assertRaises(main.ConfigurationError):
                        load_analyzer_settings(path)

    def test_invalid_urls_depth_limits_and_kline_limits(self) -> None:
        for bad_url in (
            "http://api.example.com/v1/messages",
            "ftp://127.0.0.1:20128/v1/messages",
            "https:///v1/messages",
            "https://api.example.com/v1/messages ",
            "",
        ):
            doc = _minimal_valid_settings()
            doc["ai_messages_url"] = bad_url
            with tempfile.TemporaryDirectory() as tmp:
                path = _write_json(Path(tmp), "settings.json", doc)
                with self.assertRaises(main.ConfigurationError):
                    load_analyzer_settings(path)

        for loopback_url in (
            "http://127.0.0.1:20128/v1/messages",
            "http://localhost:20128/v1/messages",
        ):
            doc = _minimal_valid_settings()
            doc["ai_messages_url"] = loopback_url
            with tempfile.TemporaryDirectory() as tmp:
                path = _write_json(Path(tmp), "settings.json", doc)
                loaded = load_analyzer_settings(path)
                self.assertEqual(loaded.ai_messages_url, loopback_url)

        for bad_depth in (0, 15, 2000):
            doc = _minimal_valid_settings()
            doc["depth_limit_selected_symbols"] = bad_depth
            with tempfile.TemporaryDirectory() as tmp:
                path = _write_json(Path(tmp), "settings.json", doc)
                with self.assertRaises(main.ConfigurationError):
                    load_analyzer_settings(path)

        for bad_kline in (0, 101):
            doc = _minimal_valid_settings()
            doc["kline_limit_per_interval"] = bad_kline
            with tempfile.TemporaryDirectory() as tmp:
                path = _write_json(Path(tmp), "settings.json", doc)
                with self.assertRaises(main.ConfigurationError):
                    load_analyzer_settings(path)

    def test_ai_api_version_and_auth_mode_and_structured_output(self) -> None:
        for empty_ver in (None, "", "   "):
            doc = _minimal_valid_settings()
            doc["ai_api_version"] = empty_ver
            with tempfile.TemporaryDirectory() as tmp:
                path = _write_json(Path(tmp), "settings.json", doc)
                self.assertIsNone(load_analyzer_settings(path).ai_api_version)

        doc = _minimal_valid_settings()
        doc["ai_auth_mode"] = "bearer"
        doc["ai_structured_output_supported"] = True
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(Path(tmp), "settings.json", doc)
            settings = load_analyzer_settings(path)
            self.assertEqual(settings.ai_auth_mode, "bearer")
            self.assertIs(settings.ai_structured_output_supported, True)

        doc["ai_auth_mode"] = "invalid"
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(Path(tmp), "settings.json", doc)
            with self.assertRaises(main.ConfigurationError):
                load_analyzer_settings(path)

    def test_secrets_validation_and_redaction(self) -> None:
        bot_token = "123456:TEST_BOT_TOKEN_SECRET"
        api_key = "sk-ant-TEST_API_KEY_SECRET"

        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(
                Path(tmp),
                "secrets.json",
                {"telegram_bot_token": bot_token, "ai_api_key": api_key},
            )
            secrets = load_analyzer_secrets(path)

        self.assertEqual(secrets.telegram_bot_token, bot_token)
        self.assertEqual(secrets.ai_api_key, api_key)
        self.assertNotIn(bot_token, repr(secrets))
        self.assertNotIn(api_key, repr(secrets))

        redactor = AnalyzerSecretRedactor(
            telegram_bot_token=bot_token, ai_api_key=api_key
        )
        self.assertNotIn(bot_token, repr(redactor))
        self.assertNotIn(api_key, repr(redactor))

        exc = RuntimeError(
            f"POST https://api.telegram.org/bot{bot_token}/sendMessage failed with key={api_key}"
        )
        sanitized = sanitize_analyzer_exception(exc, redactor)
        self.assertNotIn(bot_token, sanitized)
        self.assertNotIn(api_key, sanitized)
        self.assertIn("[REDACTED_TOKEN]", sanitized)
        self.assertIn("[REDACTED_API_KEY]", sanitized)

        for bad_secret in ("", "   ", "REPLACE_WITH_KEY", "YOUR_TOKEN_HERE", "<token>"):
            with tempfile.TemporaryDirectory() as tmp:
                path = _write_json(
                    Path(tmp),
                    "secrets.json",
                    {"telegram_bot_token": bad_secret, "ai_api_key": api_key},
                )
                with self.assertRaises(main.ConfigurationError) as ctx:
                    load_analyzer_secrets(path)
                self.assertNotIn(api_key, str(ctx.exception))

    def test_secrets_json_is_gitignored(self) -> None:
        gitignore = (main.BASE_DIR / ".gitignore").read_text(encoding="utf-8")
        lines = {line.strip() for line in gitignore.splitlines()}
        self.assertTrue("/secrets.json" in lines or "secrets.json" in lines)

    def test_ai_effort_and_thinking_adaptive_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            doc = _minimal_valid_settings()
            path = _write_json(Path(tmp), "settings.json", doc)
            defaulted = load_analyzer_settings(path)
            self.assertEqual(defaulted.ai_effort, "medium")
            self.assertIs(defaulted.ai_thinking_adaptive, True)

            for level in ("low", "medium", "high", "xhigh", "max", None):
                doc["ai_effort"] = level
                doc["ai_thinking_adaptive"] = False
                path = _write_json(Path(tmp), "settings.json", doc)
                loaded = load_analyzer_settings(path)
                self.assertEqual(loaded.ai_effort, level)
                self.assertIs(loaded.ai_thinking_adaptive, False)

            for bad_effort in ("", "HIGH", "ultra", 123, True):
                doc = _minimal_valid_settings()
                doc["ai_effort"] = bad_effort
                path = _write_json(Path(tmp), "settings.json", doc)
                with self.assertRaises(main.ConfigurationError):
                    load_analyzer_settings(path)

            doc = _minimal_valid_settings()
            doc["ai_thinking_adaptive"] = "true"
            path = _write_json(Path(tmp), "settings.json", doc)
            with self.assertRaises(main.ConfigurationError):
                load_analyzer_settings(path)

    def test_answer_budget_covers_the_reasoning_tokens_of_adaptive_thinking(self) -> None:
        # The analyzer prompt carries the whole market snapshot, so the answer
        # budget must also cover the reasoning tokens of the adaptive mode.
        # A 4096 budget truncates the answer at the 'high' effort level.
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(Path(tmp), "settings.json", _minimal_valid_settings())
            settings = load_analyzer_settings(path)
        self.assertEqual(settings.ai_max_tokens, DEFAULT_AI_MAX_TOKENS)
        self.assertGreaterEqual(settings.ai_max_tokens, 8192)


if __name__ == "__main__":
    unittest.main()

"""Tests for the Binance Futures Market Monitor program.

The tests use only the standard library test facilities and never contact
Binance or Telegram.
"""

import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import dataclasses
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import main  # noqa: E402  (the project root must be importable first)


VALID_SETTINGS = {
    "check_interval_minutes": 60,
    "time_reference": "utc",
    "min_quote_volume_usdt": 20000000,
    "request_timeout_seconds": 15,
    "max_retries": 3,
    "retry_delays_seconds": [5, 10, 20],
    "max_data_age_minutes": 5,
    "log_retention_files": 7,
    "excluded_assets": ["USDC", "FDUSD"],
}


def write_settings(directory, overrides=None, drop_keys=()):
    """Write a settings document into directory and return its path."""
    document = dict(VALID_SETTINGS)
    if overrides:
        document.update(overrides)
    for key in drop_keys:
        document.pop(key, None)
    path = Path(directory) / "settings.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


class SettingsValidationTests(unittest.TestCase):
    """Loading settings validates shape, types, and ranges."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = self._directory.name
        self.addCleanup(self._directory.cleanup)

    def test_valid_settings_are_loaded(self):
        settings = main.load_settings(write_settings(self.directory))
        self.assertEqual(settings.check_interval_minutes, 60)
        self.assertEqual(settings.time_reference, "utc")
        self.assertEqual(str(settings.min_quote_volume_usdt), "20000000")
        self.assertEqual(settings.request_timeout_seconds, 15)
        self.assertEqual(settings.max_retries, 3)
        self.assertEqual(settings.retry_delays_seconds, (5, 10, 20))
        self.assertEqual(settings.max_data_age_minutes, 5)
        self.assertEqual(settings.log_retention_files, 7)
        self.assertEqual(settings.excluded_assets, ("USDC", "FDUSD"))

    def test_missing_file_is_rejected(self):
        with self.assertRaises(main.ConfigurationError):
            main.load_settings(Path(self.directory) / "absent.json")

    def test_malformed_json_is_rejected(self):
        path = Path(self.directory) / "settings.json"
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(main.ConfigurationError):
            main.load_settings(path)

    def test_non_object_root_is_rejected(self):
        path = Path(self.directory) / "settings.json"
        path.write_text("[1, 2, 3]", encoding="utf-8")
        with self.assertRaises(main.ConfigurationError):
            main.load_settings(path)

    def test_missing_required_key_is_rejected(self):
        path = write_settings(self.directory, drop_keys=("max_retries",))
        with self.assertRaises(main.ConfigurationError) as caught:
            main.load_settings(path)
        self.assertIn("max_retries", str(caught.exception))

    def test_boolean_is_never_accepted_as_integer(self):
        for key in (
            "check_interval_minutes",
            "request_timeout_seconds",
            "max_retries",
            "max_data_age_minutes",
            "log_retention_files",
        ):
            with self.subTest(setting=key):
                path = write_settings(self.directory, overrides={key: True})
                with self.assertRaises(main.ConfigurationError):
                    main.load_settings(path)

    def test_boolean_inside_retry_delays_is_rejected(self):
        path = write_settings(self.directory, overrides={"retry_delays_seconds": [5, True, 20]})
        with self.assertRaises(main.ConfigurationError):
            main.load_settings(path)

    def test_log_retention_files_lower_bound(self):
        path = write_settings(self.directory, overrides={"log_retention_files": 0})
        with self.assertRaises(main.ConfigurationError):
            main.load_settings(path)

    def test_log_retention_files_upper_bound(self):
        path = write_settings(self.directory, overrides={"log_retention_files": 8})
        with self.assertRaises(main.ConfigurationError):
            main.load_settings(path)

    def test_log_retention_files_accepts_boundary_values(self):
        for value in (1, 7):
            with self.subTest(value=value):
                path = write_settings(self.directory, overrides={"log_retention_files": value})
                self.assertEqual(main.load_settings(path).log_retention_files, value)

    def test_time_reference_must_be_utc(self):
        path = write_settings(self.directory, overrides={"time_reference": "Asia/Jakarta"})
        with self.assertRaises(main.ConfigurationError):
            main.load_settings(path)

    def test_check_interval_must_be_thirty_or_sixty(self):
        for value in (15, 45, 90):
            with self.subTest(value=value):
                path = write_settings(self.directory, overrides={"check_interval_minutes": value})
                with self.assertRaises(main.ConfigurationError):
                    main.load_settings(path)
        for value in (30, 60):
            with self.subTest(value=value):
                path = write_settings(self.directory, overrides={"check_interval_minutes": value})
                main.load_settings(path)

    def test_max_retries_range(self):
        for value in (-1, 4):
            with self.subTest(value=value):
                path = write_settings(self.directory, overrides={"max_retries": value})
                with self.assertRaises(main.ConfigurationError):
                    main.load_settings(path)

    def test_retry_delays_must_cover_max_retries(self):
        path = write_settings(
            self.directory,
            overrides={"max_retries": 3, "retry_delays_seconds": [5, 10]},
        )
        with self.assertRaises(main.ConfigurationError):
            main.load_settings(path)

    def test_retry_delays_must_be_positive(self):
        path = write_settings(self.directory, overrides={"retry_delays_seconds": [5, 0, 20]})
        with self.assertRaises(main.ConfigurationError):
            main.load_settings(path)

    def test_request_timeout_must_be_positive(self):
        path = write_settings(self.directory, overrides={"request_timeout_seconds": 0})
        with self.assertRaises(main.ConfigurationError):
            main.load_settings(path)

    def test_max_data_age_must_be_positive(self):
        path = write_settings(self.directory, overrides={"max_data_age_minutes": 0})
        with self.assertRaises(main.ConfigurationError):
            main.load_settings(path)

    def test_min_quote_volume_parsed_with_decimal_not_float(self):
        path = write_settings(
            self.directory, overrides={"min_quote_volume_usdt": "20000000.5"}
        )
        settings = main.load_settings(path)
        self.assertEqual(str(settings.min_quote_volume_usdt), "20000000.5")

    def test_min_quote_volume_rejects_float_value(self):
        path = write_settings(
            self.directory, overrides={"min_quote_volume_usdt": 20000000.5}
        )
        with self.assertRaises(main.ConfigurationError):
            main.load_settings(path)

    def test_min_quote_volume_rejects_non_finite_value(self):
        path = write_settings(
            self.directory, overrides={"min_quote_volume_usdt": "NaN"}
        )
        with self.assertRaises(main.ConfigurationError):
            main.load_settings(path)

    def test_min_quote_volume_must_be_positive(self):
        path = write_settings(self.directory, overrides={"min_quote_volume_usdt": 0})
        with self.assertRaises(main.ConfigurationError):
            main.load_settings(path)

    def test_shipped_settings_file_carries_the_documented_initial_values(self):
        document = json.loads(main.SETTINGS_FILE.read_text(encoding="utf-8"))
        self.assertEqual(document["check_interval_minutes"], 60)
        self.assertEqual(document["time_reference"], "utc")
        self.assertEqual(document["min_quote_volume_usdt"], 20000000)
        self.assertEqual(document["request_timeout_seconds"], 15)
        self.assertEqual(document["max_retries"], 3)
        self.assertEqual(document["retry_delays_seconds"], [5, 10, 20])
        self.assertEqual(document["max_data_age_minutes"], 5)
        self.assertEqual(document["log_retention_files"], 7)
        self.assertEqual(document["excluded_assets"], ["USDC", "STABLE"])

    def test_shipped_settings_file_loads_cleanly(self):
        main.load_default_settings()


class ExcludedAssetsGateTests(unittest.TestCase):
    """The exclusion list is a gate that stops the program until it is filled."""

    def test_empty_list_is_rejected(self):
        with self.assertRaises(main.ConfigurationError) as caught:
            main.validate_excluded_assets([])
        self.assertIn("excluded_assets", str(caught.exception))

    def test_missing_key_is_rejected(self):
        with self.assertRaises(main.ConfigurationError):
            main.validate_excluded_assets(None)

    def test_non_list_is_rejected(self):
        with self.assertRaises(main.ConfigurationError):
            main.validate_excluded_assets("USDC")

    def test_blank_code_is_rejected(self):
        with self.assertRaises(main.ConfigurationError):
            main.validate_excluded_assets(["USDC", "  "])

    def test_lowercase_code_is_rejected(self):
        with self.assertRaises(main.ConfigurationError):
            main.validate_excluded_assets(["usdc"])

    def test_padded_code_is_rejected(self):
        with self.assertRaises(main.ConfigurationError):
            main.validate_excluded_assets([" USDC"])

    def test_duplicate_code_is_rejected(self):
        with self.assertRaises(main.ConfigurationError):
            main.validate_excluded_assets(["USDC", "USDC"])

    def test_valid_list_is_accepted(self):
        self.assertEqual(
            main.validate_excluded_assets(["USDC", "FDUSD", "TUSD"]),
            ("USDC", "FDUSD", "TUSD"),
        )


class PythonVersionGuardTests(unittest.TestCase):
    """Older interpreters are rejected before any other work."""

    def test_current_interpreter_is_accepted(self):
        main.ensure_python_version()

    def test_older_interpreter_is_rejected(self):
        with self.assertRaises(main.ConfigurationError) as caught:
            main.ensure_python_version((3, 9, 18))
        message = str(caught.exception)
        self.assertIn("3.10", message)
        self.assertIn(str(main.EXIT_CODE_INVALID_CONFIGURATION), message)

    def test_boundary_interpreter_is_accepted(self):
        main.ensure_python_version((3, 10, 0))

    def test_main_returns_two_for_old_interpreter(self):
        original = main.sys.version_info
        try:
            main.sys.version_info = (3, 9, 0, "final", 0)
            self.assertEqual(main.main([]), main.EXIT_CODE_INVALID_CONFIGURATION)
        finally:
            main.sys.version_info = original


class PathResolutionTests(unittest.TestCase):
    """Every path is resolved against the folder that holds main.py."""

    def test_base_directory_is_the_main_py_folder(self):
        self.assertEqual(main.BASE_DIR, PROJECT_ROOT)
        self.assertTrue(main.BASE_DIR.is_absolute())

    def test_runtime_files_live_in_the_project_folder(self):
        self.assertEqual(main.SETTINGS_FILE.parent, main.BASE_DIR)
        self.assertEqual(main.SECRETS_FILE.parent, main.BASE_DIR)
        self.assertEqual(main.STATE_FILE.parent, main.BASE_DIR)
        self.assertEqual(main.LOG_DIRECTORY.parent, main.BASE_DIR)
        self.assertEqual(main.INSTANCE_LOCK_FILE.parent, main.BASE_DIR)

    def test_project_path_helper_stays_inside_the_project_folder(self):
        self.assertEqual(main.project_path("deploy", "x.service"), main.BASE_DIR / "deploy" / "x.service")

    def test_paths_do_not_depend_on_the_working_directory(self):
        original = os.getcwd()
        try:
            os.chdir(tempfile.gettempdir())
            self.assertEqual(main.BASE_DIR, PROJECT_ROOT)
            self.assertTrue(main.SETTINGS_FILE.is_absolute())
        finally:
            os.chdir(original)


class SecretsLoaderTests(unittest.TestCase):
    """The secrets loader accepts only a complete, real credentials file."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = self._directory.name
        self.addCleanup(self._directory.cleanup)

    def write_secrets(self, document):
        path = Path(self.directory) / "secrets.json"
        if isinstance(document, str):
            path.write_text(document, encoding="utf-8")
        else:
            path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def valid_document(self):
        return {
            "telegram_bot_token": "123456789:AAH0aVeryLongTokenValue_0123456789",
            "telegram_chat_id": "-1001234567890",
        }

    def test_valid_secrets_are_loaded(self):
        secrets = main.load_secrets(self.write_secrets(self.valid_document()))
        self.assertEqual(
            secrets.telegram_bot_token, "123456789:AAH0aVeryLongTokenValue_0123456789"
        )
        self.assertEqual(secrets.telegram_chat_id, "-1001234567890")

    def test_missing_file_is_rejected(self):
        with self.assertRaises(main.ConfigurationError):
            main.load_secrets(Path(self.directory) / "absent.json")

    def test_malformed_json_is_rejected(self):
        with self.assertRaises(main.ConfigurationError):
            main.load_secrets(self.write_secrets("{not json"))

    def test_non_object_root_is_rejected(self):
        with self.assertRaises(main.ConfigurationError):
            main.load_secrets(self.write_secrets(["token"]))

    def test_missing_key_is_rejected(self):
        document = self.valid_document()
        del document["telegram_chat_id"]
        with self.assertRaises(main.ConfigurationError) as caught:
            main.load_secrets(self.write_secrets(document))
        self.assertIn("telegram_chat_id", str(caught.exception))

    def test_non_string_value_is_rejected(self):
        document = self.valid_document()
        document["telegram_chat_id"] = 12345
        with self.assertRaises(main.ConfigurationError) as caught:
            main.load_secrets(self.write_secrets(document))
        self.assertIn("telegram_chat_id", str(caught.exception))

    def test_whitespace_only_value_is_rejected(self):
        document = self.valid_document()
        document["telegram_bot_token"] = "   "
        with self.assertRaises(main.ConfigurationError) as caught:
            main.load_secrets(self.write_secrets(document))
        self.assertIn("telegram_bot_token", str(caught.exception))

    def test_placeholder_token_is_rejected(self):
        document = self.valid_document()
        document["telegram_bot_token"] = "REPLACE_WITH_YOUR_TELEGRAM_BOT_TOKEN"
        with self.assertRaises(main.ConfigurationError) as caught:
            main.load_secrets(self.write_secrets(document))
        self.assertIn("telegram_bot_token", str(caught.exception))

    def test_placeholder_chat_id_is_rejected(self):
        document = self.valid_document()
        document["telegram_chat_id"] = "REPLACE_WITH_YOUR_TELEGRAM_CHAT_ID"
        with self.assertRaises(main.ConfigurationError) as caught:
            main.load_secrets(self.write_secrets(document))
        self.assertIn("telegram_chat_id", str(caught.exception))

    def test_error_message_never_contains_a_secret_value(self):
        token = "123456789:AAH0aVeryLongTokenValue_0123456789"
        document = self.valid_document()
        document["telegram_bot_token"] = token
        document["telegram_chat_id"] = ""
        with self.assertRaises(main.ConfigurationError) as caught:
            main.load_secrets(self.write_secrets(document))
        message = str(caught.exception)
        self.assertNotIn(token, message)
        self.assertNotIn("123456789:AAH", message)

    def test_shipped_example_file_carries_placeholders_only(self):
        document = json.loads(
            (PROJECT_ROOT / "secrets.example.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            sorted(document),
            ["ai_api_key", "telegram_bot_token", "telegram_chat_id"],
        )
        for value in document.values():
            self.assertTrue(value.startswith("REPLACE_"))


class RuntimeStateTests(unittest.TestCase):
    """The runtime state is fail-closed and is replaced atomically."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = self._directory.name
        self.addCleanup(self._directory.cleanup)
        self.state_path = Path(self.directory) / "state.json"

    def write_state(self, document):
        if isinstance(document, str):
            self.state_path.write_text(document, encoding="utf-8")
        else:
            self.state_path.write_text(json.dumps(document), encoding="utf-8")
        return self.state_path

    def valid_document(self):
        return {
            "binance_418_halt": False,
            "next_fetch_not_before_utc": None,
            "blocked_at_utc": None,
            "blocked_until_utc": None,
            "manual_recovery_note": "",
        }

    def test_valid_state_is_loaded(self):
        state = main.load_state(self.write_state(self.valid_document()))
        self.assertFalse(state.binance_418_halt)
        self.assertIsNone(state.next_fetch_not_before_utc)
        self.assertIsNone(state.blocked_at_utc)
        self.assertIsNone(state.blocked_until_utc)
        self.assertEqual(state.manual_recovery_note, "")

    def test_missing_file_is_rejected(self):
        with self.assertRaises(main.ConfigurationError):
            main.load_state(self.state_path)

    def test_malformed_json_is_rejected(self):
        with self.assertRaises(main.ConfigurationError):
            main.load_state(self.write_state("{not json"))

    def test_non_object_root_is_rejected(self):
        with self.assertRaises(main.ConfigurationError):
            main.load_state(self.write_state([1, 2, 3]))

    def test_missing_key_is_rejected(self):
        document = self.valid_document()
        del document["blocked_at_utc"]
        with self.assertRaises(main.ConfigurationError) as caught:
            main.load_state(self.write_state(document))
        self.assertIn("blocked_at_utc", str(caught.exception))

    def test_unexpected_key_is_rejected(self):
        document = self.valid_document()
        document["market_data"] = []
        with self.assertRaises(main.ConfigurationError):
            main.load_state(self.write_state(document))

    def test_wrong_type_for_halt_flag_is_rejected(self):
        document = self.valid_document()
        document["binance_418_halt"] = "false"
        with self.assertRaises(main.ConfigurationError):
            main.load_state(self.write_state(document))

    def test_wrong_type_for_manual_note_is_rejected(self):
        document = self.valid_document()
        document["manual_recovery_note"] = 12
        with self.assertRaises(main.ConfigurationError):
            main.load_state(self.write_state(document))

    def test_naive_timestamp_is_rejected(self):
        document = self.valid_document()
        document["blocked_at_utc"] = "2026-12-01T10:00:00"
        with self.assertRaises(main.ConfigurationError) as caught:
            main.load_state(self.write_state(document))
        self.assertIn("blocked_at_utc", str(caught.exception))

    def test_non_utc_timestamp_is_rejected(self):
        document = self.valid_document()
        document["blocked_at_utc"] = "2026-12-01T10:00:00+07:00"
        with self.assertRaises(main.ConfigurationError):
            main.load_state(self.write_state(document))

    def test_malformed_timestamp_is_rejected(self):
        document = self.valid_document()
        document["next_fetch_not_before_utc"] = "not a timestamp"
        with self.assertRaises(main.ConfigurationError):
            main.load_state(self.write_state(document))

    def test_utc_timestamp_is_accepted_and_normalized(self):
        document = self.valid_document()
        document["blocked_at_utc"] = "2026-12-01T10:00:00Z"
        state = main.load_state(self.write_state(document))
        self.assertEqual(
            state.blocked_at_utc, datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        )

    def test_state_write_is_atomic_and_replaces_the_file(self):
        original = main.RuntimeState(binance_418_halt=False)
        main.write_state(self.state_path, original)
        updated = main.RuntimeState(
            binance_418_halt=True,
            blocked_at_utc=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            manual_recovery_note="cleared after review",
        )
        main.write_state(self.state_path, updated)
        reloaded = main.load_state(self.state_path)
        self.assertTrue(reloaded.binance_418_halt)
        self.assertEqual(reloaded.manual_recovery_note, "cleared after review")
        self.assertEqual(
            reloaded.blocked_at_utc, datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        )

    def test_no_temporary_file_is_left_behind(self):
        main.write_state(self.state_path, main.RuntimeState())
        leftovers = [
            name
            for name in os.listdir(self.directory)
            if name != "state.json"
        ]
        self.assertEqual(leftovers, [])

    def test_failed_write_preserves_the_previous_valid_state(self):
        main.write_state(self.state_path, main.RuntimeState(binance_418_halt=False))
        original = self.state_path.read_text(encoding="utf-8")
        failing = main.RuntimeState(binance_418_halt=True)

        def exploding_replace(source, target):
            raise OSError("replacement failed")

        original_replace = os.replace
        os.replace = exploding_replace
        try:
            with self.assertRaises(OSError):
                main.write_state(self.state_path, failing)
        finally:
            os.replace = original_replace

        self.assertEqual(self.state_path.read_text(encoding="utf-8"), original)
        self.assertFalse(main.load_state(self.state_path).binance_418_halt)
        leftovers = [
            name for name in os.listdir(self.directory) if name != "state.json"
        ]
        self.assertEqual(leftovers, [])

    def test_saved_state_round_trips(self):
        state = main.RuntimeState(
            binance_418_halt=True,
            next_fetch_not_before_utc=datetime(
                2026, 12, 1, 11, 30, tzinfo=timezone.utc
            ),
            blocked_at_utc=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            blocked_until_utc=datetime(2026, 12, 1, 10, 5, tzinfo=timezone.utc),
            manual_recovery_note="note",
        )
        main.write_state(self.state_path, state)
        self.assertEqual(main.load_state(self.state_path), state)

    def test_invalid_state_never_overwrites_the_previous_valid_file(self):
        main.write_state(self.state_path, main.RuntimeState())
        original = self.state_path.read_text(encoding="utf-8")
        naive = datetime(2026, 12, 1, 10, 0)
        with self.assertRaises(main.ConfigurationError):
            main.write_state(
                self.state_path, main.RuntimeState(blocked_at_utc=naive)
            )
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), original)


class ArgumentHandlingTests(unittest.TestCase):
    """Only the documented command lines are accepted."""
    def test_no_argument_selects_routine_mode(self):
        self.assertFalse(main.parse_arguments([]).once)

    def test_once_selects_single_run_mode(self):
        self.assertTrue(main.parse_arguments(["--once"]).once)

    def test_unknown_argument_is_rejected(self):
        with self.assertRaises(main.ConfigurationError):
            main.parse_arguments(["--run-everywhere"])

    def test_main_returns_two_for_unknown_argument(self):
        self.assertEqual(
            main.main(["--unknown"]), main.EXIT_CODE_INVALID_CONFIGURATION
        )


class ExitCodeTests(unittest.TestCase):
    """Exit codes are defined in one place."""

    def test_exit_code_values(self):
        self.assertEqual(main.EXIT_CODE_SUCCESS, 0)
        self.assertEqual(main.EXIT_CODE_RUNTIME_FAILURE, 1)
        self.assertEqual(main.EXIT_CODE_INVALID_CONFIGURATION, 2)
        self.assertEqual(main.EXIT_CODE_BINANCE_418_HALT, 78)


class FixedConstantTests(unittest.TestCase):
    """Fixed values are code constants, not settings."""

    def test_constant_values(self):
        self.assertEqual(main.TOP_N, 5)
        self.assertEqual(main.BOTTOM_N, 5)
        self.assertEqual(main.MIN_RANKED_PAIRS, 10)
        self.assertEqual(main.TELEGRAM_MAX_CHARS, 4096)
        self.assertEqual(main.CLOCK_SKEW_TOLERANCE_MS, 1000)
        self.assertEqual(main.STARTUP_SYNC_RETRY_SECONDS, 60)

    def test_constants_are_not_settings_keys(self):
        for key in ("top_n", "bottom_n", "min_ranked_pairs", "telegram_max_chars"):
            self.assertNotIn(key, main.REQUIRED_SETTING_KEYS)


class RepositoryFileTests(unittest.TestCase):
    """The distributed file set matches the documented project structure."""

    def test_expected_files_exist(self):
        for relative in (
            "main.py",
            "settings.json",
            "secrets.example.json",
            "state.example.json",
            "requirements.txt",
            ".gitignore",
            "README.md",
            "deploy/binance-market-monitor.service",
            "deploy/binance-market-monitor-task.xml",
            "tests/test_main.py",
        ):
            with self.subTest(path=relative):
                self.assertTrue((PROJECT_ROOT / relative).is_file(), relative)

    def test_requirements_pin_a_single_http_client(self):
        lines = [
            line.strip()
            for line in (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertEqual(lines, ["requests==2.34.2"])

    def test_gitignore_excludes_runtime_files_only(self):
        content = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
        for pattern in ("/secrets.json", "/state.json", "/logs/", "/.instance.lock"):
            self.assertIn(pattern, content)
        self.assertNotIn("/secrets.example.json", content)
        self.assertNotIn("/state.example.json", content)

    def test_example_files_carry_placeholders_and_initial_values_only(self):
        secrets_example = json.loads(
            (PROJECT_ROOT / "secrets.example.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            sorted(secrets_example),
            ["ai_api_key", "telegram_bot_token", "telegram_chat_id"],
        )
        for value in secrets_example.values():
            self.assertTrue(value.startswith("REPLACE_"))

        state_example = json.loads(
            (PROJECT_ROOT / "state.example.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            sorted(state_example),
            [
                "binance_418_halt",
                "blocked_at_utc",
                "blocked_until_utc",
                "manual_recovery_note",
                "next_fetch_not_before_utc",
            ],
        )
        self.assertIs(state_example["binance_418_halt"], False)
        self.assertIsNone(state_example["next_fetch_not_before_utc"])
        self.assertIsNone(state_example["blocked_at_utc"])
        self.assertIsNone(state_example["blocked_until_utc"])
        self.assertEqual(state_example["manual_recovery_note"], "")


class DeploymentDefinitionTests(unittest.TestCase):
    """The Windows task and the Ubuntu service definitions match the PRD."""

    def setUp(self):
        self.service_text = (
            PROJECT_ROOT / "deploy" / "binance-market-monitor.service"
        ).read_text(encoding="utf-8")
        self.task_bytes = (PROJECT_ROOT / "deploy" / "binance-market-monitor-task.xml").read_bytes()

    def service_directive(self, name):
        matches = [
            line for line in self.service_text.splitlines() if line.strip().startswith(name + "=")
        ]
        self.assertTrue(matches, name)
        return matches[0].strip().split("=", 1)[1]

    def service_has(self, section, directive, value):
        """Assert a directive sits in the named section with the expected value."""
        lines = self.service_text.splitlines()
        index = next(
            i for i, line in enumerate(lines) if line.strip().split("=")[0].strip() == section
        )
        end = len(lines)
        for later in lines[index + 1:]:
            if later.strip().startswith("["):
                end = index + 1 + lines[index + 1 :].index(later)
                break
        for line in lines[index + 1 : end]:
            if line.strip().startswith(directive + "="):
                self.assertEqual(line.strip().split("=", 1)[1], value, directive)
                return
        self.fail(f"{directive}={value} not found in [{section}]")

    def parse_task(self):
        import xml.etree.ElementTree as ET

        root = ET.fromstring(self.task_bytes.decode("utf-16"))
        ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"

        def find(name):
            return root.find(".//" + ns + name)

        return root, ns, find

    def test_task_is_utf16_with_declaration(self):
        text = self.task_bytes.decode("utf-16")
        self.assertIn('encoding="UTF-16"', text[:80])
        self.assertIn("UTF-16", text)

    def test_task_carries_boot_trigger_and_no_recurring_trigger(self):
        _, ns, find = self.parse_task()
        self.assertIsNotNone(find("BootTrigger"))
        self.assertIsNone(find("CalendarTrigger"))
        self.assertIsNone(find("TimeTrigger"))
        self.assertIsNone(find("DailyTrigger"))
        self.assertIsNone(find("WeeklyTrigger"))

    def test_task_has_ignore_new_and_unlimited_runtime(self):
        _, ns, find = self.parse_task()
        self.assertEqual(find("MultipleInstancesPolicy").text, "IgnoreNew")
        self.assertEqual(find("ExecutionTimeLimit").text, "PT0S")

    def test_task_keeps_batteries_running(self):
        _, ns, find = self.parse_task()
        self.assertEqual(find("DisallowStartIfOnBatteries").text, "false")
        self.assertEqual(find("StopIfGoingOnBatteries").text, "false")

    def test_task_has_no_restart_on_failure(self):
        _, ns, find = self.parse_task()
        self.assertIsNone(find("RestartOnFailure"))

    def test_service_restart_policy(self):
        self.service_has("[Service]", "Restart", "on-failure")
        self.service_has("[Service]", "RestartSec", "300")
        self.service_has("[Service]", "RestartPreventExitStatus", "2 78")

    def test_service_start_limits_are_in_unit(self):
        self.service_has("[Unit]", "StartLimitIntervalSec", "1800")
        self.service_has("[Unit]", "StartLimitBurst", "3")

    def test_service_identity_and_working_directory(self):
        self.service_has("[Service]", "User", "binance-monitor")
        self.service_has("[Service]", "Group", "binance-monitor")
        self.service_has("[Service]", "WorkingDirectory", "/opt/binance-market-monitor")
        self.assertTrue(self.service_directive("ExecStart").startswith("/"))

    def test_service_wants_multi_user(self):
        self.service_has("[Install]", "WantedBy", "multi-user.target")
        self.service_has("[Service]", "Type", "simple")


class LoggingTests(unittest.TestCase):
    """The log folder keeps UTC lines, a bounded file count, and no secrets."""

    BOT_TOKEN = "123456789:AAH0aVeryLongTokenValue_0123456789"
    CHAT_ID = "-1001234567890"

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)

        self.settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=7,
            excluded_assets=("USDC",),
        )
        self.secrets = main.Secrets(
            telegram_bot_token=self.BOT_TOKEN, telegram_chat_id=self.CHAT_ID
        )
        self.log_directory = self.directory / "logs"

    def tearDown(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()
        for name in main._HTTP_LIBRARY_LOGGERS:
            logging.getLogger(name).setLevel(logging.NOTSET)
        main._ACTIVE_REDACTOR = None

    def configure(self, console=False):
        return main.configure_logging(
            self.settings, self.secrets, self.log_directory, console=console
        )

    def log_files(self):
        return sorted(path.name for path in self.log_directory.iterdir())

    def read_log(self):
        return (self.log_directory / main.LOG_FILE_NAME).read_text(encoding="utf-8")

    def test_log_directory_is_created_when_missing(self):
        self.assertFalse(self.log_directory.exists())
        self.configure()
        self.assertTrue(self.log_directory.is_dir())

    def test_handler_rotates_at_midnight_in_utc(self):
        setup = self.configure()
        self.assertEqual(setup.file_handler.when, "MIDNIGHT")
        self.assertTrue(setup.file_handler.utc)

    def test_backup_count_keeps_the_file_count_within_the_limit(self):
        setup = self.configure()
        self.assertEqual(setup.file_handler.backupCount, 6)

    def test_backup_count_follows_the_retention_setting(self):
        settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=1,
            excluded_assets=("USDC",),
        )
        setup = main.configure_logging(
            settings, self.secrets, self.log_directory, console=False
        )
        self.assertEqual(setup.file_handler.backupCount, 0)

    def test_line_timestamps_are_utc(self):
        setup = self.configure()
        setup.events.info("utc check")
        for line in self.read_log().splitlines():
            self.assertIn(" UTC | ", line)

    def test_line_timestamp_matches_the_utc_wall_clock(self):
        setup = self.configure()
        before = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        setup.events.info("utc check")
        after = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        line = self.read_log().splitlines()[0]
        stamp = line.split(" UTC | ")[0]
        self.assertIn(stamp, (before, after))

    def test_formatter_converter_is_gmtime(self):
        setup = self.configure()
        self.assertEqual(setup.file_handler.formatter.converter, time.gmtime)

    def test_rotation_at_midnight_utc_keeps_at_most_seven_files(self):
        setup = self.configure()
        handler = setup.file_handler
        base = self.log_directory / main.LOG_FILE_NAME
        for day in range(20, 28):
            archive = self.log_directory / ("%s.2026-11-%02d" % (main.LOG_FILE_NAME, day))
            archive.write_text("archive\n", encoding="utf-8")
        handler.doRollover()
        self.assertLessEqual(len(self.log_files()), 7)
        self.assertTrue(base.exists())

    def test_rotation_removes_the_oldest_archive_first(self):
        setup = self.configure()
        handler = setup.file_handler
        for day in range(20, 28):
            (self.log_directory / ("%s.2026-11-%02d" % (main.LOG_FILE_NAME, day))).write_text(
                "archive\n", encoding="utf-8"
            )
        handler.doRollover()
        remaining = self.log_files()
        self.assertNotIn("%s.2026-11-20" % main.LOG_FILE_NAME, remaining)
        self.assertIn("%s.2026-11-27" % main.LOG_FILE_NAME, remaining)

    def test_token_is_masked_in_a_log_message(self):
        setup = self.configure()
        setup.events.info("sending to bot %s now" % self.BOT_TOKEN)
        content = self.read_log()
        self.assertNotIn(self.BOT_TOKEN, content)
        self.assertNotIn("AAH0aVeryLongTokenValue", content)

    def test_token_url_pattern_is_masked(self):
        setup = self.configure()
        setup.events.info("url https://api.telegram.org/bot%s/sendMessage" % self.BOT_TOKEN)
        content = self.read_log()
        self.assertNotIn(self.BOT_TOKEN, content)
        self.assertIn("[REDACTED_TOKEN]", content)

    def test_bare_token_url_pattern_without_the_configured_token_is_masked(self):
        setup = self.configure()
        setup.events.info("url https://api.telegram.org/bot999999:OtherTokenValue/sendMessage")
        content = self.read_log()
        self.assertNotIn("OtherTokenValue", content)

    def test_chat_id_is_masked_except_its_last_four_characters(self):
        setup = self.configure()
        setup.events.info("chat %s" % self.CHAT_ID)
        content = self.read_log()
        self.assertNotIn(self.CHAT_ID, content)
        self.assertIn(self.CHAT_ID[-4:], content)

    def test_exception_message_is_masked(self):
        setup = self.configure()
        error = RuntimeError("failed for %s" % self.BOT_TOKEN)
        setup.events.error("telegram", error)
        content = self.read_log()
        self.assertNotIn(self.BOT_TOKEN, content)
        self.assertIn("RuntimeError", content)

    def test_sanitize_exception_returns_class_and_masked_message(self):
        redactor = main.SecretRedactor(self.BOT_TOKEN, self.CHAT_ID)
        error = RuntimeError("boom %s" % self.BOT_TOKEN)
        text = main.sanitize_exception(error, redactor)
        self.assertTrue(text.startswith("RuntimeError"))
        self.assertNotIn(self.BOT_TOKEN, text)

    def test_urllib3_debug_record_is_dropped(self):
        setup = self.configure()
        urllib3_logger = logging.getLogger("urllib3.connectionpool")
        urllib3_logger.setLevel(logging.DEBUG)
        urllib3_logger.debug("GET https://api.telegram.org/bot%s/sendMessage" % self.BOT_TOKEN)
        content = self.read_log()
        self.assertNotIn("AAH0aVeryLongTokenValue", content)
        self.assertNotIn("urllib3.connectionpool", content)

    def test_requests_debug_record_is_dropped(self):
        setup = self.configure()
        requests_logger = logging.getLogger("requests.packages.urllib3")
        requests_logger.setLevel(logging.DEBUG)
        requests_logger.debug("GET https://api.telegram.org/bot%s/sendMessage" % self.BOT_TOKEN)
        self.assertNotIn("AAH0aVeryLongTokenValue", self.read_log())

    def test_http_library_loggers_are_held_at_warning(self):
        self.configure()
        for name in ("urllib3", "requests"):
            self.assertGreaterEqual(logging.getLogger(name).level, logging.WARNING)

    def test_console_handler_carries_the_redaction_filter(self):
        setup = self.configure(console=True)
        console_handlers = [
            handler
            for handler in logging.getLogger().handlers
            if isinstance(handler, logging.StreamHandler)
            and not hasattr(handler, "baseFilename")
        ]
        self.assertTrue(console_handlers)
        for handler in console_handlers:
            self.assertTrue(
                any(isinstance(f, main.SecretRedactionFilter) for f in handler.filters)
            )

    def test_every_handler_carries_the_redaction_filter(self):
        setup = self.configure(console=True)
        for handler in logging.getLogger().handlers:
            if getattr(handler, "binance_monitor_handler", False):
                self.assertTrue(
                    any(isinstance(f, main.SecretRedactionFilter) for f in handler.filters)
                )

    def test_events_cover_the_required_facts(self):
        setup = self.configure()
        setup.events.check_started("routine", "2026-12-01 00:00")
        setup.events.check_finished("completed", 1.5)
        setup.events.eligible_pair_count(300)
        setup.events.filtered_pair_count(120)
        setup.events.ranked_results(
            "strongest",
            [{"symbol": "BTCUSDT", "change": "+1.0%", "price": "1.00", "volume": "1.00"}],
        )
        setup.events.send_outcome("DELIVERED")
        setup.events.cancellation("exchange_info_invalid")
        setup.events.binance_request(
            "/fapi/v1/time", "200", 12.0, "X-MBX-USED-WEIGHT-1M", "3"
        )
        setup.events.error("binance", RuntimeError("boom"))
        content = self.read_log()
        for fragment in (
            "check started",
            "check finished",
            "eligible pairs",
            "filtered pairs",
            "ranked result",
            "telegram outcome",
            "round cancelled",
            "binance request",
            "X-MBX-USED-WEIGHT-1M",
            "error",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, content)

    def test_request_body_is_never_accepted_by_the_event_logger(self):
        import inspect

        signature = inspect.signature(main.MonitorLogger.binance_request)
        self.assertNotIn("body", signature.parameters)
        self.assertNotIn("payload", signature.parameters)


class RecordedHttpCalls:
    """Records every outbound HTTP call made through the requests library.

    The Binance client is delivered by a later work item, so the tests that
    prove "no request was made" intercept the pinned HTTP client itself. Any
    implementation of the client goes through these entry points.
    """

    def __init__(self):
        self.calls = []

    def install(self, test):
        import requests

        original_get = requests.get
        original_request = requests.request
        original_session_request = requests.Session.request

        def recorded_get(url, *args, **kwargs):
            self.calls.append(url)
            return original_get(url, *args, **kwargs)

        def recorded_request(method, url, *args, **kwargs):
            self.calls.append(url)
            return original_request(method, url, *args, **kwargs)

        def recorded_session_request(self_session, method, url, *args, **kwargs):
            self.calls.append(url)
            return original_session_request(self_session, method, url, *args, **kwargs)

        requests.get = recorded_get
        requests.request = recorded_request
        requests.Session.request = recorded_session_request

        def restore():
            requests.get = original_get
            requests.request = original_request
            requests.Session.request = original_session_request

        test.addCleanup(restore)
        return self


class StartupSequenceTests(unittest.TestCase):
    """The startup order is fixed and no market request precedes the halt check."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)

        self.settings_path = self.directory / "settings.json"
        self.settings_path.write_text(json.dumps(VALID_SETTINGS), encoding="utf-8")
        self.secrets_path = self.directory / "secrets.json"
        self.secrets_path.write_text(
            json.dumps(
                {
                    "telegram_bot_token": "123456789:AAH0aVeryLongTokenValue_0123456789",
                    "telegram_chat_id": "-1001234567890",
                }
            ),
            encoding="utf-8",
        )
        self.state_path = self.directory / "state.json"
        self.lock_path = self.directory / ".instance.lock"
        self.log_directory = self.directory / "logs"

    def write_state(self, document):
        self.state_path.write_text(json.dumps(document), encoding="utf-8")
        return self.state_path

    def valid_state(self):
        return {
            "binance_418_halt": False,
            "next_fetch_not_before_utc": None,
            "blocked_at_utc": None,
            "blocked_until_utc": None,
            "manual_recovery_note": "",
        }

    def patch_paths(self):
        """Point the module at the temporary folder for the duration of a test."""
        originals = {
            "SETTINGS_FILE": main.SETTINGS_FILE,
            "SECRETS_FILE": main.SECRETS_FILE,
            "STATE_FILE": main.STATE_FILE,
            "INSTANCE_LOCK_FILE": main.INSTANCE_LOCK_FILE,
            "LOG_DIRECTORY": main.LOG_DIRECTORY,
        }
        main.SETTINGS_FILE = self.settings_path
        main.SECRETS_FILE = self.secrets_path
        main.STATE_FILE = self.state_path
        main.INSTANCE_LOCK_FILE = self.lock_path
        main.LOG_DIRECTORY = self.log_directory
        self.addCleanup(self.restore_paths, originals)

    def restore_paths(self, originals):
        for name, value in originals.items():
            setattr(main, name, value)

    def tearDown(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()
        main._ACTIVE_REDACTOR = None

    def test_settings_failure_stops_before_secrets_are_read(self):
        self.settings_path.write_text(json.dumps({"time_reference": "utc"}), encoding="utf-8")
        calls = RecordedHttpCalls().install(self)
        code = main.main([])
        self.assertEqual(code, main.EXIT_CODE_INVALID_CONFIGURATION)
        self.assertEqual(calls.calls, [])

    def test_secrets_failure_stops_before_the_state_is_read(self):
        self.secrets_path.unlink()
        calls = RecordedHttpCalls().install(self)
        code = main.main([])
        self.assertEqual(code, main.EXIT_CODE_INVALID_CONFIGURATION)
        self.assertEqual(calls.calls, [])

    def test_missing_state_stops_before_any_market_request(self):
        calls = RecordedHttpCalls().install(self)
        code = main.main([])
        self.assertEqual(code, main.EXIT_CODE_INVALID_CONFIGURATION)
        self.assertEqual(calls.calls, [])

    def test_active_halt_marker_exits_with_seventy_eight_before_any_request(self):
        self.write_state(
            {
                "binance_418_halt": True,
                "next_fetch_not_before_utc": None,
                "blocked_at_utc": "2026-12-01T10:00:00+00:00",
                "blocked_until_utc": "2026-12-01T10:05:00+00:00",
                "manual_recovery_note": "under review",
            }
        )
        self.patch_paths()
        calls = RecordedHttpCalls().install(self)
        code = main.main([])
        self.assertEqual(code, main.EXIT_CODE_BINANCE_418_HALT)
        self.assertEqual(calls.calls, [])

    def test_active_halt_marker_also_stops_the_one_shot_mode(self):
        document = self.valid_state()
        document["binance_418_halt"] = True
        self.write_state(document)
        self.patch_paths()
        self.assertEqual(
            main.main(["--once"]), main.EXIT_CODE_BINANCE_418_HALT
        )

    def test_active_halt_marker_is_not_cleared_by_the_program(self):
        document = self.valid_state()
        document["binance_418_halt"] = True
        document["blocked_at_utc"] = "2026-12-01T10:00:00+00:00"
        self.write_state(document)
        self.patch_paths()
        main.main([])
        stored = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertTrue(stored["binance_418_halt"])
        self.assertEqual(stored["blocked_at_utc"], "2026-12-01T10:00:00+00:00")

    def test_halt_marker_check_runs_before_the_lock_is_taken(self):
        """A halted run leaves no lock file behind, proving the order."""
        document = self.valid_state()
        document["binance_418_halt"] = True
        self.write_state(document)
        self.patch_paths()
        main.main([])
        self.assertFalse(self.lock_path.exists())

    def test_the_runner_receives_the_validated_context(self):
        self.write_state(self.valid_state())
        self.patch_paths()
        captured = {}

        def runner(context):
            captured["context"] = context
            return main.EXIT_CODE_SUCCESS

        self.assertEqual(main.main([], runner=runner), main.EXIT_CODE_SUCCESS)
        context = captured["context"]
        self.assertFalse(context.options.once)
        self.assertEqual(context.settings.check_interval_minutes, 60)
        self.assertFalse(context.state.binance_418_halt)
        self.assertIsNotNone(context.binance)

    def test_the_context_state_follows_the_store(self):
        self.write_state(self.valid_state())
        self.patch_paths()
        captured = {}

        def runner(context):
            context.store.replace(binance_418_halt=True)
            captured["context"] = context
            return main.EXIT_CODE_SUCCESS

        main.main([], runner=runner)
        self.assertTrue(captured["context"].state.binance_418_halt)

    def test_a_held_lock_stops_the_run_with_exit_code_one(self):
        self.write_state(self.valid_state())
        self.patch_paths()
        holder = main.InstanceLock(self.lock_path)
        holder.acquire()
        self.addCleanup(holder.release)

        reached = []

        def runner(context):
            reached.append(True)
            return main.EXIT_CODE_SUCCESS

        self.assertEqual(main.main([], runner=runner), main.EXIT_CODE_RUNTIME_FAILURE)
        self.assertEqual(reached, [])

    def test_the_lock_is_shared_by_both_modes(self):
        self.write_state(self.valid_state())
        self.patch_paths()
        holder = main.InstanceLock(self.lock_path)
        holder.acquire()
        self.addCleanup(holder.release)
        self.assertEqual(
            main.main(["--once"], runner=lambda context: main.EXIT_CODE_SUCCESS),
            main.EXIT_CODE_RUNTIME_FAILURE,
        )

    def test_the_one_shot_mode_reaches_the_runner(self):
        self.write_state(self.valid_state())
        self.patch_paths()
        captured = {}

        def runner(context):
            captured["options"] = context.options
            return main.EXIT_CODE_SUCCESS

        main.main(["--once"], runner=runner)
        self.assertTrue(captured["options"].once)


class ExitCodeMappingTests(unittest.TestCase):
    """Every outcome is mapped to one documented exit code."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)

        self.settings_path = self.directory / "settings.json"
        self.settings_path.write_text(json.dumps(VALID_SETTINGS), encoding="utf-8")
        self.secrets_path = self.directory / "secrets.json"
        self.secrets_path.write_text(
            json.dumps(
                {
                    "telegram_bot_token": "123456789:AAH0aVeryLongTokenValue_0123456789",
                    "telegram_chat_id": "-1001234567890",
                }
            ),
            encoding="utf-8",
        )
        self.state_path = self.directory / "state.json"
        self.state_path.write_text(
            json.dumps(
                {
                    "binance_418_halt": False,
                    "next_fetch_not_before_utc": None,
                    "blocked_at_utc": None,
                    "blocked_until_utc": None,
                    "manual_recovery_note": "",
                }
            ),
            encoding="utf-8",
        )
        originals = {
            "SETTINGS_FILE": main.SETTINGS_FILE,
            "SECRETS_FILE": main.SECRETS_FILE,
            "STATE_FILE": main.STATE_FILE,
            "INSTANCE_LOCK_FILE": main.INSTANCE_LOCK_FILE,
            "LOG_DIRECTORY": main.LOG_DIRECTORY,
        }
        main.SETTINGS_FILE = self.settings_path
        main.SECRETS_FILE = self.secrets_path
        main.STATE_FILE = self.state_path
        main.INSTANCE_LOCK_FILE = self.directory / ".instance.lock"
        main.LOG_DIRECTORY = self.directory / "logs"

        def restore():
            for name, value in originals.items():
                setattr(main, name, value)

        self.addCleanup(restore)

    def tearDown(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()
        main._ACTIVE_REDACTOR = None

    def test_successful_runner_returns_zero(self):
        self.assertEqual(
            main.main([], runner=lambda context: main.EXIT_CODE_SUCCESS),
            main.EXIT_CODE_SUCCESS,
        )

    def test_runtime_failure_returns_one(self):
        self.assertEqual(
            main.main([], runner=lambda context: main.EXIT_CODE_RUNTIME_FAILURE),
            main.EXIT_CODE_RUNTIME_FAILURE,
        )

    def test_unexpected_exception_is_not_swallowed(self):
        def failing(context):
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            main.main([], runner=failing)

    def test_the_lock_is_released_when_the_runner_raises(self):
        def failing(context):
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            main.main([], runner=failing)
        lock = main.InstanceLock(self.directory / ".instance.lock")
        lock.acquire()
        self.assertTrue(lock.held)
        lock.release()


class InstanceLockTests(unittest.TestCase):
    """The single-instance lock is non-blocking and shared by both modes."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)
        self.lock_path = self.directory / ".instance.lock"

    def test_the_lock_is_taken_and_released(self):
        lock = main.InstanceLock(self.lock_path)
        self.assertFalse(lock.held)
        lock.acquire()
        self.assertTrue(lock.held)
        lock.release()
        self.assertFalse(lock.held)

    def test_a_second_holder_is_refused(self):
        first = main.InstanceLock(self.lock_path)
        first.acquire()
        self.addCleanup(first.release)
        second = main.InstanceLock(self.lock_path)
        with self.assertRaises(main.InstanceLockError):
            second.acquire()
        self.assertFalse(second.held)

    def test_the_lock_can_be_taken_again_after_it_is_released(self):
        first = main.InstanceLock(self.lock_path)
        first.acquire()
        first.release()
        second = main.InstanceLock(self.lock_path)
        second.acquire()
        self.addCleanup(second.release)
        self.assertTrue(second.held)

    def test_releasing_twice_is_harmless(self):
        lock = main.InstanceLock(self.lock_path)
        lock.acquire()
        lock.release()
        lock.release()
        self.assertFalse(lock.held)

    def test_the_lock_file_holds_no_secret(self):
        lock = main.InstanceLock(self.lock_path)
        lock.acquire()
        # The locked byte cannot be read while the lock is held on Windows, so
        # the file is inspected once the lock has been given up.
        lock.release()
        content = self.lock_path.read_bytes()
        self.assertNotIn(b"123456789", content)
        self.assertNotIn(b"AAH0aVeryLongTokenValue", content)
        self.assertNotIn(b"-1001234567890", content)

    def test_the_lock_file_records_the_owning_process_id(self):
        lock = main.InstanceLock(self.lock_path)
        lock.acquire()
        lock.release()
        content = self.lock_path.read_bytes().decode("ascii", "replace")
        self.assertIn(str(os.getpid()), content)

    def test_a_lock_file_that_cannot_be_opened_is_reported(self):
        directory = self.directory / "locked"
        directory.mkdir()
        lock = main.InstanceLock(directory)
        with self.assertRaises(main.InstanceLockError):
            lock.acquire()


class LockContentionAcrossProcessesTests(unittest.TestCase):
    """A second process is refused the lock while the first one holds it."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)
        self.lock_path = self.directory / ".instance.lock"

    def test_a_child_process_cannot_take_a_held_lock(self):
        lock = main.InstanceLock(self.lock_path)
        lock.acquire()
        self.addCleanup(lock.release)

        script = (
            "import sys, pathlib\n"
            "sys.path.insert(0, %r)\n"
            "import main\n"
            "lock = main.InstanceLock(pathlib.Path(%r))\n"
            "try:\n"
            "    lock.acquire()\n"
            "except main.InstanceLockError:\n"
            "    sys.exit(3)\n"
            "sys.exit(0)\n"
            % (str(PROJECT_ROOT), str(self.lock_path))
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 3, result.stderr)

    def test_a_child_process_takes_the_lock_after_it_is_released(self):
        lock = main.InstanceLock(self.lock_path)
        lock.acquire()
        lock.release()

        script = (
            "import sys, pathlib\n"
            "sys.path.insert(0, %r)\n"
            "import main\n"
            "lock = main.InstanceLock(pathlib.Path(%r))\n"
            "lock.acquire()\n"
            "print('acquired')\n"
            % (str(PROJECT_ROOT), str(self.lock_path))
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("acquired", result.stdout)


class CleanShutdownTests(unittest.TestCase):
    """An operator signal ends the run cleanly with exit code zero."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)

        self.settings_path = self.directory / "settings.json"
        self.settings_path.write_text(json.dumps(VALID_SETTINGS), encoding="utf-8")
        self.secrets_path = self.directory / "secrets.json"
        self.secrets_path.write_text(
            json.dumps(
                {
                    "telegram_bot_token": "123456789:AAH0aVeryLongTokenValue_0123456789",
                    "telegram_chat_id": "-1001234567890",
                }
            ),
            encoding="utf-8",
        )
        self.state_path = self.directory / "state.json"
        self.state_path.write_text(
            json.dumps(
                {
                    "binance_418_halt": False,
                    "next_fetch_not_before_utc": None,
                    "blocked_at_utc": None,
                    "blocked_until_utc": None,
                    "manual_recovery_note": "",
                }
            ),
            encoding="utf-8",
        )
        originals = {
            "SETTINGS_FILE": main.SETTINGS_FILE,
            "SECRETS_FILE": main.SECRETS_FILE,
            "STATE_FILE": main.STATE_FILE,
            "INSTANCE_LOCK_FILE": main.INSTANCE_LOCK_FILE,
            "LOG_DIRECTORY": main.LOG_DIRECTORY,
        }
        main.SETTINGS_FILE = self.settings_path
        main.SECRETS_FILE = self.secrets_path
        main.STATE_FILE = self.state_path
        main.INSTANCE_LOCK_FILE = self.directory / ".instance.lock"
        main.LOG_DIRECTORY = self.directory / "logs"

        def restore():
            for name, value in originals.items():
                setattr(main, name, value)

        self.addCleanup(restore)

    def tearDown(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()
        main._ACTIVE_REDACTOR = None

    def test_sigint_ends_the_run_with_exit_code_zero(self):
        def runner(context):
            signal.raise_signal(signal.SIGINT)
            return main.EXIT_CODE_RUNTIME_FAILURE

        self.assertEqual(main.main([], runner=runner), main.EXIT_CODE_SUCCESS)

    def test_sigterm_ends_the_run_with_exit_code_zero(self):
        def runner(context):
            signal.raise_signal(signal.SIGTERM)
            return main.EXIT_CODE_RUNTIME_FAILURE

        self.assertEqual(main.main([], runner=runner), main.EXIT_CODE_SUCCESS)

    def test_a_keyboard_interrupt_ends_the_run_with_exit_code_zero(self):
        def runner(context):
            raise KeyboardInterrupt()

        self.assertEqual(main.main([], runner=runner), main.EXIT_CODE_SUCCESS)

    def test_the_lock_is_released_after_a_clean_shutdown(self):
        def runner(context):
            signal.raise_signal(signal.SIGINT)
            return main.EXIT_CODE_SUCCESS

        main.main([], runner=runner)
        lock = main.InstanceLock(self.directory / ".instance.lock")
        lock.acquire()
        self.addCleanup(lock.release)
        self.assertTrue(lock.held)

    def test_the_previous_signal_handlers_are_restored(self):
        before = signal.getsignal(signal.SIGINT)
        with main.shutdown_on_signal():
            self.assertNotEqual(signal.getsignal(signal.SIGINT), before)
        self.assertEqual(signal.getsignal(signal.SIGINT), before)


class FakeResponse:
    """A minimal stand-in for a requests response."""

    def __init__(self, status_code=200, payload=None, headers=None, body=None):
        self.status_code = status_code
        self.headers = dict(headers or {})
        self._payload = payload
        self._body = body

    def json(self):
        if self._body is not None:
            raise ValueError("no JSON object could be decoded")
        return self._payload


class FakeSession:
    """A requests session stand-in that records every call."""

    def __init__(self, responses=None, error=None):
        self.responses = list(responses or [])
        self.error = error
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append({"url": url, "params": params, "timeout": timeout})
        if self.error is not None:
            raise self.error
        if not self.responses:
            raise AssertionError("no answer was prepared for %s" % url)
        answer = self.responses.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


class BinanceClientTests(unittest.TestCase):
    """The Binance client applies the timeout, reads the usage header, and
    turns HTTP 429 and HTTP 418 into the documented control states."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)

        self.settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=7,
            excluded_assets=("USDC",),
        )
        self.secrets = main.Secrets(
            telegram_bot_token="123456789:AAH0aVeryLongTokenValue_0123456789",
            telegram_chat_id="-1001234567890",
        )
        self.log_directory = self.directory / "logs"
        self.setup = main.configure_logging(
            self.settings, self.secrets, self.log_directory, console=False
        )
        self.addCleanup(self.remove_handlers)
        self.state_path = self.directory / "state.json"
        self.clock = {"monotonic": 1000.0, "utc": datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)}
        self.slept = []
        self.store = main.RuntimeStateStore(
            path=self.state_path, state=main.RuntimeState()
        )
        main.write_state(self.state_path, self.store.state)

    def remove_handlers(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()
        main._ACTIVE_REDACTOR = None

    def monotonic(self):
        return self.clock["monotonic"]

    def utc_now(self):
        return self.clock["utc"]

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.clock["monotonic"] += seconds

    def client(self, session):
        return main.BinanceClient(
            self.settings,
            self.store,
            self.setup.events,
            session=session,
            monotonic=self.monotonic,
            utc_now=self.utc_now,
            sleep=self.sleep,
        )

    def read_log(self):
        return (self.log_directory / main.LOG_FILE_NAME).read_text(encoding="utf-8")

    # -- timeout ----------------------------------------------------------

    def test_the_configured_timeout_is_the_single_request_timeout(self):
        session = FakeSession([FakeResponse(payload={"serverTime": 1})])
        self.client(session).get("/fapi/v1/time")
        self.assertEqual(session.calls[0]["timeout"], 15)
        self.assertEqual(session.calls[0]["url"], "https://fapi.binance.com/fapi/v1/time")

    def test_no_parameter_is_sent_when_none_is_given(self):
        session = FakeSession([FakeResponse(payload={"serverTime": 1})])
        self.client(session).get("/fapi/v1/ticker/24hr")
        self.assertIsNone(session.calls[0]["params"])

    def test_a_timeout_cancels_the_round(self):
        import requests

        session = FakeSession(
            error=requests.exceptions.ReadTimeout("read timed out")
        )
        client = self.client(session)
        with self.assertRaises(main.BinanceRequestError) as caught:
            client.get("/fapi/v1/time")
        self.assertEqual(caught.exception.reason, "binance_timeout")

    def test_a_connection_error_cancels_the_round(self):
        import requests

        session = FakeSession(
            error=requests.exceptions.ConnectionError("connection refused")
        )
        client = self.client(session)
        with self.assertRaises(main.BinanceRequestError) as caught:
            client.get("/fapi/v1/time")
        self.assertEqual(caught.exception.reason, "binance_connection_error")

    def test_a_failed_request_is_never_repeated(self):
        import requests

        session = FakeSession(
            error=requests.exceptions.ConnectionError("connection refused")
        )
        client = self.client(session)
        with self.assertRaises(main.BinanceRequestError):
            client.get("/fapi/v1/time")
        with self.assertRaises(main.BinanceRequestError):
            client.get("/fapi/v1/exchangeInfo")
        self.assertEqual(len(session.calls), 1)

    # -- usage header -----------------------------------------------------

    def test_the_usage_header_name_and_value_are_recorded(self):
        session = FakeSession(
            [
                FakeResponse(
                    payload={"serverTime": 1},
                    headers={"X-MBX-USED-WEIGHT-1M": "12"},
                )
            ]
        )
        response = self.client(session).get("/fapi/v1/time")
        self.assertEqual(response.usage_header, "X-MBX-USED-WEIGHT-1M")
        self.assertEqual(response.usage_value, "12")
        self.assertIn("X-MBX-USED-WEIGHT-1M", self.read_log())
        self.assertIn("12", self.read_log())

    def test_a_missing_usage_header_does_not_invalidate_the_data(self):
        session = FakeSession([FakeResponse(payload={"serverTime": 42})])
        response = self.client(session).get("/fapi/v1/time")
        self.assertIsNone(response.usage_header)
        self.assertIsNone(response.usage_value)
        self.assertEqual(response.payload, {"serverTime": 42})

    def test_the_bare_weight_header_is_not_read(self):
        session = FakeSession(
            [
                FakeResponse(
                    payload={"serverTime": 1},
                    headers={"X-MBX-USED-WEIGHT": "99"},
                )
            ]
        )
        response = self.client(session).get("/fapi/v1/time")
        self.assertIsNone(response.usage_header)

    def test_a_header_with_another_interval_is_read(self):
        session = FakeSession(
            [
                FakeResponse(
                    payload={"serverTime": 1},
                    headers={"X-MBX-USED-WEIGHT-1H": "7"},
                )
            ]
        )
        response = self.client(session).get("/fapi/v1/time")
        self.assertEqual(response.usage_header, "X-MBX-USED-WEIGHT-1H")
        self.assertEqual(response.usage_value, "7")

    # -- other statuses ---------------------------------------------------

    def test_status_403_cancels_the_round(self):
        session = FakeSession([FakeResponse(status_code=403)])
        client = self.client(session)
        with self.assertRaises(main.BinanceRequestError) as caught:
            client.get("/fapi/v1/time")
        self.assertEqual(caught.exception.reason, "binance_http_status_403")

    def test_status_408_cancels_the_round(self):
        session = FakeSession([FakeResponse(status_code=408)])
        client = self.client(session)
        with self.assertRaises(main.BinanceRequestError) as caught:
            client.get("/fapi/v1/time")
        self.assertEqual(caught.exception.reason, "binance_http_status_408")

    def test_status_500_cancels_the_round(self):
        session = FakeSession([FakeResponse(status_code=500)])
        client = self.client(session)
        with self.assertRaises(main.BinanceRequestError) as caught:
            client.get("/fapi/v1/time")
        self.assertEqual(caught.exception.reason, "binance_http_status_500")

    def test_an_unreadable_body_cancels_the_round(self):
        session = FakeSession([FakeResponse(body="not json")])
        client = self.client(session)
        with self.assertRaises(main.BinanceRequestError) as caught:
            client.get("/fapi/v1/time")
        self.assertEqual(caught.exception.reason, "binance_unreadable_response")

    # -- HTTP 429 ---------------------------------------------------------

    def test_429_with_a_valid_retry_after_stores_the_wait(self):
        session = FakeSession(
            [FakeResponse(status_code=429, headers={"Retry-After": "60"})]
        )
        client = self.client(session)
        with self.assertRaises(main.BinanceRateLimited) as caught:
            client.get("/fapi/v1/time")
        self.assertEqual(caught.exception.retry_after, 60)
        stored = main.load_state(self.state_path)
        self.assertEqual(
            stored.next_fetch_not_before_utc,
            datetime(2026, 12, 1, 10, 1, tzinfo=timezone.utc),
        )

    def test_429_without_a_retry_after_stores_nothing(self):
        session = FakeSession([FakeResponse(status_code=429)])
        client = self.client(session)
        with self.assertRaises(main.BinanceRateLimited) as caught:
            client.get("/fapi/v1/time")
        self.assertIsNone(caught.exception.retry_after)
        self.assertIsNone(
            main.load_state(self.state_path).next_fetch_not_before_utc
        )

    def test_429_with_a_malformed_retry_after_stores_nothing(self):
        for value in ("soon", "-5", "12.5", "", "1e3"):
            with self.subTest(value=value):
                session = FakeSession(
                    [FakeResponse(status_code=429, headers={"Retry-After": value})]
                )
                client = self.client(session)
                with self.assertRaises(main.BinanceRateLimited) as caught:
                    client.get("/fapi/v1/time")
                self.assertIsNone(caught.exception.retry_after)
                self.assertIsNone(
                    main.load_state(self.state_path).next_fetch_not_before_utc
                )

    def test_429_stops_the_further_requests_of_the_round(self):
        session = FakeSession(
            [
                FakeResponse(status_code=429, headers={"Retry-After": "60"}),
                FakeResponse(payload={"symbols": []}),
            ]
        )
        client = self.client(session)
        with self.assertRaises(main.BinanceRateLimited):
            client.get("/fapi/v1/time")
        with self.assertRaises(main.BinanceRateLimited):
            client.get("/fapi/v1/exchangeInfo")
        self.assertEqual(len(session.calls), 1)

    def test_429_from_the_time_endpoint_stores_the_wait(self):
        session = FakeSession(
            [FakeResponse(status_code=429, headers={"Retry-After": "30"})]
        )
        client = self.client(session)
        with self.assertRaises(main.BinanceRateLimited):
            client.get("/fapi/v1/time")
        self.assertEqual(
            main.load_state(self.state_path).next_fetch_not_before_utc,
            datetime(2026, 12, 1, 10, 0, 30, tzinfo=timezone.utc),
        )

    def test_a_new_round_may_start_after_a_rate_limit(self):
        session = FakeSession(
            [
                FakeResponse(status_code=429, headers={"Retry-After": "60"}),
                FakeResponse(payload={"serverTime": 1}),
            ]
        )
        client = self.client(session)
        with self.assertRaises(main.BinanceRateLimited):
            client.get("/fapi/v1/time")
        client.begin_round()
        self.clock["monotonic"] += 60
        response = client.get("/fapi/v1/time")
        self.assertEqual(response.payload, {"serverTime": 1})

    # -- the wait ---------------------------------------------------------

    def test_no_request_is_sent_while_the_wait_is_active(self):
        self.store.replace(
            next_fetch_not_before_utc=datetime(2026, 12, 1, 10, 1, tzinfo=timezone.utc)
        )
        session = FakeSession([FakeResponse(payload={"serverTime": 1})])
        client = self.client(session)
        client.get("/fapi/v1/time")
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(self.slept, [60.0])

    def test_the_wait_is_measured_with_the_monotonic_counter(self):
        """The remaining wait follows the monotonic counter, not the wall clock."""
        self.store.replace(
            next_fetch_not_before_utc=datetime(2026, 12, 1, 10, 1, tzinfo=timezone.utc)
        )

        def backward_wall_clock_sleep(seconds):
            self.slept.append(seconds)
            self.clock["monotonic"] += seconds
            # The wall clock moves an hour back while the program waits. The
            # wait was measured once, so it must not grow because of it.
            self.clock["utc"] = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

        session = FakeSession([FakeResponse(payload={"serverTime": 1})])
        client = main.BinanceClient(
            self.settings,
            self.store,
            self.setup.events,
            session=session,
            monotonic=self.monotonic,
            utc_now=self.utc_now,
            sleep=backward_wall_clock_sleep,
        )
        client.get("/fapi/v1/time")
        self.assertEqual(self.slept, [60.0])
        self.assertEqual(len(session.calls), 1)

    def test_the_wait_is_cleared_before_the_first_request_after_it_elapsed(self):
        self.store.replace(
            next_fetch_not_before_utc=datetime(2026, 12, 1, 10, 1, tzinfo=timezone.utc)
        )
        session = FakeSession([FakeResponse(payload={"serverTime": 1})])
        client = self.client(session)
        client.get("/fapi/v1/time")
        self.assertIsNone(
            main.load_state(self.state_path).next_fetch_not_before_utc
        )

    def test_the_stored_wait_survives_a_restart(self):
        self.store.replace(
            next_fetch_not_before_utc=datetime(2026, 12, 1, 10, 1, tzinfo=timezone.utc)
        )
        reloaded = main.RuntimeStateStore(
            path=self.state_path, state=main.load_state(self.state_path)
        )
        session = FakeSession([FakeResponse(payload={"serverTime": 1})])
        client = main.BinanceClient(
            self.settings,
            reloaded,
            self.setup.events,
            session=session,
            monotonic=self.monotonic,
            utc_now=self.utc_now,
            sleep=self.sleep,
        )
        client.get("/fapi/v1/time")
        self.assertEqual(self.slept, [60.0])
        self.assertEqual(len(session.calls), 1)

    def test_an_elapsed_stored_wait_sends_the_request_right_away(self):
        self.store.replace(
            next_fetch_not_before_utc=datetime(2026, 12, 1, 9, 59, tzinfo=timezone.utc)
        )
        session = FakeSession([FakeResponse(payload={"serverTime": 1})])
        client = self.client(session)
        client.get("/fapi/v1/time")
        self.assertEqual(self.slept, [])
        self.assertEqual(len(session.calls), 1)
        self.assertIsNone(
            main.load_state(self.state_path).next_fetch_not_before_utc
        )

    # -- HTTP 418 ---------------------------------------------------------

    def test_418_stores_the_halt_marker(self):
        session = FakeSession([FakeResponse(status_code=418)])
        client = self.client(session)
        with self.assertRaises(main.BinanceHalt):
            client.get("/fapi/v1/time")
        stored = main.load_state(self.state_path)
        self.assertTrue(stored.binance_418_halt)
        self.assertEqual(
            stored.blocked_at_utc, datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        )
        self.assertIsNone(stored.blocked_until_utc)

    def test_418_with_a_retry_after_stores_the_blocked_until_moment(self):
        session = FakeSession(
            [FakeResponse(status_code=418, headers={"Retry-After": "120"})]
        )
        client = self.client(session)
        with self.assertRaises(main.BinanceHalt):
            client.get("/fapi/v1/time")
        stored = main.load_state(self.state_path)
        self.assertTrue(stored.binance_418_halt)
        self.assertEqual(
            stored.blocked_until_utc, datetime(2026, 12, 1, 10, 2, tzinfo=timezone.utc)
        )

    def test_418_stops_the_further_requests_of_the_round(self):
        session = FakeSession(
            [FakeResponse(status_code=418), FakeResponse(payload={"symbols": []})]
        )
        client = self.client(session)
        with self.assertRaises(main.BinanceHalt):
            client.get("/fapi/v1/time")
        with self.assertRaises(main.BinanceHalt):
            client.get("/fapi/v1/exchangeInfo")
        self.assertEqual(len(session.calls), 1)

    def test_the_halt_marker_stays_after_the_blocked_until_moment(self):
        session = FakeSession(
            [FakeResponse(status_code=418, headers={"Retry-After": "120"})]
        )
        client = self.client(session)
        with self.assertRaises(main.BinanceHalt):
            client.get("/fapi/v1/time")
        self.clock["utc"] = datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)
        stored = main.load_state(self.state_path)
        self.assertTrue(stored.binance_418_halt)
        self.assertLess(
            stored.blocked_until_utc,
            datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc),
        )

    # -- the log ----------------------------------------------------------

    def test_the_request_timing_and_status_are_logged(self):
        session = FakeSession([FakeResponse(payload={"serverTime": 1})])
        self.client(session).get("/fapi/v1/time")
        content = self.read_log()
        self.assertIn("binance request", content)
        self.assertIn("/fapi/v1/time", content)
        self.assertIn("status=200", content)

    def test_the_request_body_is_never_logged(self):
        session = FakeSession([FakeResponse(payload={"serverTime": 1})])
        self.client(session).get("/fapi/v1/time")
        self.assertNotIn("serverTime", self.read_log())

    def test_the_cancellation_reason_is_logged(self):
        session = FakeSession([FakeResponse(status_code=403)])
        client = self.client(session)
        with self.assertRaises(main.BinanceRequestError):
            client.get("/fapi/v1/time")
        self.assertIn("round cancelled", self.read_log())
        self.assertIn("binance_http_status_403", self.read_log())


class BinanceHaltPropagationTests(unittest.TestCase):
    """A halt raised during the run ends the program with exit code 78."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)

        self.settings_path = self.directory / "settings.json"
        self.settings_path.write_text(json.dumps(VALID_SETTINGS), encoding="utf-8")
        self.secrets_path = self.directory / "secrets.json"
        self.secrets_path.write_text(
            json.dumps(
                {
                    "telegram_bot_token": "123456789:AAH0aVeryLongTokenValue_0123456789",
                    "telegram_chat_id": "-1001234567890",
                }
            ),
            encoding="utf-8",
        )
        self.state_path = self.directory / "state.json"
        self.state_path.write_text(
            json.dumps(
                {
                    "binance_418_halt": False,
                    "next_fetch_not_before_utc": None,
                    "blocked_at_utc": None,
                    "blocked_until_utc": None,
                    "manual_recovery_note": "",
                }
            ),
            encoding="utf-8",
        )
        originals = {
            "SETTINGS_FILE": main.SETTINGS_FILE,
            "SECRETS_FILE": main.SECRETS_FILE,
            "STATE_FILE": main.STATE_FILE,
            "INSTANCE_LOCK_FILE": main.INSTANCE_LOCK_FILE,
            "LOG_DIRECTORY": main.LOG_DIRECTORY,
        }
        main.SETTINGS_FILE = self.settings_path
        main.SECRETS_FILE = self.secrets_path
        main.STATE_FILE = self.state_path
        main.INSTANCE_LOCK_FILE = self.directory / ".instance.lock"
        main.LOG_DIRECTORY = self.directory / "logs"

        def restore():
            for name, value in originals.items():
                setattr(main, name, value)

        self.addCleanup(restore)

    def tearDown(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()
        main._ACTIVE_REDACTOR = None

    def test_a_halt_during_the_run_exits_with_seventy_eight(self):
        def runner(context):
            raise main.BinanceHalt("binance_418_halt")

        self.assertEqual(
            main.main([], runner=runner), main.EXIT_CODE_BINANCE_418_HALT
        )

    def test_a_halt_during_the_run_stores_the_marker(self):
        def runner(context):
            context.store.replace(
                binance_418_halt=True,
                blocked_at_utc=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            )
            raise main.BinanceHalt("binance_418_halt")

        main.main([], runner=runner)
        stored = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertTrue(stored["binance_418_halt"])

    def test_a_halt_during_the_run_leaves_no_lock_behind(self):
        def runner(context):
            raise main.BinanceHalt("binance_418_halt")

        main.main([], runner=runner)
        lock = main.InstanceLock(self.directory / ".instance.lock")
        lock.acquire()
        self.addCleanup(lock.release)


class FakeClock:
    """A deterministic clock for the server time and the schedule.

    The server time moves forward with the monotonic counter, so a test can
    let time pass without ever touching the wall clock of the computer.
    """

    def __init__(self, server_ms):
        self.server_ms = server_ms
        self.monotonic = 0.0
        self.slept = []
        # Durations that replace the requested wait, so a test can let a sleep
        # end early.
        self.actual_sleeps = []

    def sleep(self, seconds):
        self.slept.append(seconds)
        actual = self.actual_sleeps.pop(0) if self.actual_sleeps else seconds
        self.monotonic += actual
        self.server_ms += int(actual * 1000)

    def monotonic_now(self):
        return self.monotonic

    def utc_now(self):
        return datetime.fromtimestamp(self.server_ms / 1000.0, tz=timezone.utc)


class FakeTimeSession:
    """Answers the time endpoint from a clock and refuses every other one."""

    def __init__(self, clock, payload=None, error=None, failures=0):
        self.clock = clock
        self.payload = payload
        self.error = error
        self.failures = failures
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append({"url": url, "params": params, "timeout": timeout})
        if self.failures > 0:
            self.failures -= 1
            if self.error is not None:
                raise self.error
        if url.endswith("/fapi/v1/time"):
            if self.payload is not None:
                return FakeResponse(payload=self.payload)
            return FakeResponse(payload={"serverTime": self.clock.server_ms})
        raise AssertionError("unexpected endpoint %s" % url)


class NoWallClock(datetime):
    """A datetime that refuses to read the wall clock of the computer."""

    @classmethod
    def now(cls, tz=None):
        raise AssertionError("the wall clock of the computer was read")

    @classmethod
    def utcnow(cls):
        raise AssertionError("the wall clock of the computer was read")


class RoundLimitReached(Exception):
    """Stops a routine loop after the wanted number of rounds."""


class ServerTimeTests(unittest.TestCase):
    """The official Binance time is the only reference the program uses."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)

        self.settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=7,
            excluded_assets=("USDC",),
        )
        self.secrets = main.Secrets(
            telegram_bot_token="123456789:AAH0aVeryLongTokenValue_0123456789",
            telegram_chat_id="-1001234567890",
        )
        self.setup = main.configure_logging(
            self.settings, self.secrets, self.directory / "logs", console=False
        )
        self.addCleanup(self.remove_handlers)
        self.state_path = self.directory / "state.json"
        self.store = main.RuntimeStateStore(
            path=self.state_path, state=main.RuntimeState()
        )
        main.write_state(self.state_path, self.store.state)
        # 2026-12-01T10:00:00Z in milliseconds.
        self.clock = FakeClock(1796119200000)

    def remove_handlers(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()
        main._ACTIVE_REDACTOR = None

    def client(self, session=None):
        return main.BinanceClient(
            self.settings,
            self.store,
            self.setup.events,
            session=session if session is not None else FakeTimeSession(self.clock),
            monotonic=self.clock.monotonic_now,
            utc_now=self.clock.utc_now,
            sleep=self.clock.sleep,
        )

    def context(self, client=None):
        return main.RunContext(
            options=main.RunOptions(once=True),
            settings=self.settings,
            secrets=self.secrets,
            events=self.setup.events,
            store=self.store,
            binance=client if client is not None else self.client(),
        )

    # -- the payload ------------------------------------------------------

    def test_a_positive_integer_server_time_is_accepted(self):
        value = main.parse_server_time({"serverTime": 1796119200000})
        self.assertEqual(value, 1796119200000)

    def test_a_boolean_server_time_is_rejected(self):
        with self.assertRaises(main.ServerTimeError):
            main.parse_server_time({"serverTime": True})

    def test_a_float_server_time_is_rejected(self):
        with self.assertRaises(main.ServerTimeError):
            main.parse_server_time({"serverTime": 1796119200000.0})

    def test_a_string_server_time_is_rejected(self):
        with self.assertRaises(main.ServerTimeError):
            main.parse_server_time({"serverTime": "1796119200000"})

    def test_a_zero_server_time_is_rejected(self):
        with self.assertRaises(main.ServerTimeError):
            main.parse_server_time({"serverTime": 0})

    def test_a_negative_server_time_is_rejected(self):
        with self.assertRaises(main.ServerTimeError):
            main.parse_server_time({"serverTime": -1})

    def test_a_missing_server_time_is_rejected(self):
        with self.assertRaises(main.ServerTimeError):
            main.parse_server_time({})

    def test_a_payload_that_is_not_an_object_is_rejected(self):
        with self.assertRaises(main.ServerTimeError):
            main.parse_server_time([1796119200000])

    # -- the request ------------------------------------------------------

    def test_the_time_endpoint_is_fetched(self):
        session = FakeTimeSession(self.clock)
        main.fetch_server_time(self.client(session))
        self.assertEqual(
            session.calls[0]["url"], "https://fapi.binance.com/fapi/v1/time"
        )

    def test_an_invalid_payload_cancels_the_round(self):
        session = FakeTimeSession(self.clock, payload={"serverTime": "later"})
        client = self.client(session)
        with self.assertRaises(main.ServerTimeError):
            main.fetch_server_time(client)
        with self.assertRaises(main.ServerTimeError):
            client.get("/fapi/v1/exchangeInfo")
        self.assertEqual(len(session.calls), 1)

    def test_a_failed_time_request_cancels_the_round_before_other_data(self):
        import requests

        session = FakeTimeSession(
            self.clock, error=requests.exceptions.ConnectionError("no network"), failures=1
        )
        client = self.client(session)
        with self.assertRaises(main.BinanceRequestError):
            main.fetch_server_time(client)
        self.assertEqual(len(session.calls), 1)

    def test_the_wall_clock_of_the_computer_is_never_read(self):
        original = main.datetime
        main.datetime = NoWallClock
        self.addCleanup(lambda: setattr(main, "datetime", original))
        session = FakeTimeSession(self.clock)
        current = main.fetch_server_time(self.client(session))
        self.assertEqual(current.server_time_ms, 1796119200000)

    def test_the_estimate_does_not_read_the_wall_clock_of_the_computer(self):
        original = main.datetime
        main.datetime = NoWallClock
        self.addCleanup(lambda: setattr(main, "datetime", original))
        current = main.BinanceTime(server_time_ms=1000, received_monotonic=100.0)
        self.assertEqual(current.estimate_ms(100.5), 1500)
        self.assertEqual(
            current.reference_datetime(), datetime(1970, 1, 1, 0, 0, tzinfo=timezone.utc)
        )

    def test_the_reference_time_of_the_round_is_utc_and_independent(self):
        session = FakeTimeSession(self.clock)
        current = main.fetch_server_time(self.client(session))
        reference = current.reference_datetime()
        self.assertEqual(reference.utcoffset(), timedelta(0))
        self.assertEqual(reference, datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc))

    def test_the_estimate_is_anchored_at_the_moment_the_answer_arrived(self):
        session = FakeTimeSession(self.clock)
        client = self.client(session)
        response = client.get("/fapi/v1/time")
        self.assertEqual(response.received_monotonic, self.clock.monotonic)

    # -- the estimate -----------------------------------------------------

    def test_the_estimate_adds_the_monotonic_time_since_the_answer(self):
        current = main.BinanceTime(server_time_ms=1000, received_monotonic=100.0)
        self.assertEqual(current.estimate_ms(100.0), 1000)
        self.assertEqual(current.estimate_ms(100.5), 1500)
        self.assertEqual(current.estimate_ms(101.25), 2250)

    def test_the_estimate_moves_forward_with_the_monotonic_counter(self):
        current = main.BinanceTime(server_time_ms=1000, received_monotonic=100.0)
        first = current.estimate_ms(100.0)
        second = current.estimate_ms(200.0)
        self.assertGreater(second, first)

    def test_the_reference_time_is_the_server_time_cut_to_the_minute(self):
        current = main.BinanceTime(
            server_time_ms=1796119200123, received_monotonic=0.0
        )
        reference = current.reference_datetime()
        self.assertEqual(
            reference, datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        )
        self.assertEqual(reference.tzinfo, timezone.utc)

    def test_the_reference_time_does_not_depend_on_the_time_zone(self):
        current = main.BinanceTime(
            server_time_ms=1796119200123, received_monotonic=0.0
        )
        reference = current.reference_datetime()
        self.assertEqual(reference.utcoffset(), timedelta(0))
        self.assertEqual(reference.hour, 10)
        self.assertEqual(reference.minute, 0)
        self.assertEqual(reference.day, 1)
        self.assertEqual(reference.month, 12)
        self.assertEqual(reference.year, 2026)

    def test_the_estimate_datetime_is_utc(self):
        current = main.BinanceTime(
            server_time_ms=1796119200000, received_monotonic=0.0
        )
        moment = datetime.fromtimestamp(
            current.estimate_ms(0.0) / 1000.0, tz=timezone.utc
        )
        self.assertEqual(moment.tzinfo, timezone.utc)
        self.assertEqual(moment, datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc))


class IntervalBoundaryTests(unittest.TestCase):
    """The next target is the first 30-minute interval boundary strictly after the estimate."""

    def test_the_boundary_after_a_moment_inside_a_half_hour(self):
        # 2026-12-01 10:00 UTC = 1796119200000 ms; next 30-min boundary = 10:30
        self.assertEqual(
            main.next_interval_boundary(1796119200000), 1796121000000
        )

    def test_a_moment_exactly_on_a_boundary_belongs_to_the_interval_that_ended(self):
        boundary = main.next_interval_boundary(1796119200000)
        self.assertEqual(main.next_interval_boundary(boundary), boundary + 1800000)

    def test_a_moment_one_millisecond_after_a_boundary_moves_to_the_next_interval(self):
        boundary = main.next_interval_boundary(1796119200000)
        self.assertEqual(
            main.next_interval_boundary(boundary + 1), boundary + 1800000
        )

    def test_a_moment_one_millisecond_before_a_boundary_keeps_that_boundary(self):
        boundary = main.next_interval_boundary(1796119200000)
        self.assertEqual(main.next_interval_boundary(boundary - 1), boundary)

    def test_the_boundary_is_rendered_in_utc(self):
        moment = main.boundary_datetime(1796121000000)
        self.assertEqual(moment, datetime(2026, 12, 1, 10, 30, tzinfo=timezone.utc))
        self.assertEqual(moment.tzinfo, timezone.utc)


class ScheduleTests(unittest.TestCase):
    """The schedule waits for the boundary, retries, and never replays."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)

        self.settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=7,
            excluded_assets=("USDC",),
        )
        self.secrets = main.Secrets(
            telegram_bot_token="123456789:AAH0aVeryLongTokenValue_0123456789",
            telegram_chat_id="-1001234567890",
        )
        self.setup = main.configure_logging(
            self.settings, self.secrets, self.directory / "logs", console=False
        )
        self.addCleanup(self.remove_handlers)
        self.state_path = self.directory / "state.json"
        self.store = main.RuntimeStateStore(
            path=self.state_path, state=main.RuntimeState()
        )
        main.write_state(self.state_path, self.store.state)
        # 2026-12-01T10:00:00Z in milliseconds.
        self.clock = FakeClock(1796119200000)

    def remove_handlers(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()
        main._ACTIVE_REDACTOR = None

    def client(self, session=None):
        return main.BinanceClient(
            self.settings,
            self.store,
            self.setup.events,
            session=session if session is not None else FakeTimeSession(self.clock),
            monotonic=self.clock.monotonic_now,
            utc_now=self.clock.utc_now,
            sleep=self.clock.sleep,
        )

    def scheduler(self, client=None):
        the_client = client if client is not None else self.client()
        return main.BinanceTimeScheduler(the_client, self.setup.events), the_client

    # -- the wait ---------------------------------------------------------

    def test_the_wait_ends_at_the_boundary(self):
        scheduler, client = self.scheduler()
        current = main.fetch_server_time(client)
        boundary = scheduler.next_boundary_ms(current)
        fresh = scheduler.wait_for_boundary(boundary, current)
        self.assertGreaterEqual(fresh.estimate_ms(client.monotonic()), boundary)

    def test_the_wait_sleeps_until_the_boundary(self):
        scheduler, client = self.scheduler()
        current = main.fetch_server_time(client)
        boundary = scheduler.next_boundary_ms(current)
        scheduler.wait_for_boundary(boundary, current)
        self.assertEqual(len(self.clock.slept), 1)
        self.assertAlmostEqual(self.clock.slept[0], 1800.0, places=3)

    def test_an_early_wake_waits_the_remainder_and_checks_again(self):
        scheduler, client = self.scheduler()
        current = main.fetch_server_time(client)
        boundary = scheduler.next_boundary_ms(current)
        # The first sleep ends 15 minutes before the boundary, so the
        # remainder is waited out and the official time is read again.
        self.clock.actual_sleeps = [900.0]
        fresh = scheduler.wait_for_boundary(boundary, current)
        self.assertEqual(len(self.clock.slept), 2)
        self.assertAlmostEqual(self.clock.slept[1], 900.0, places=3)
        self.assertGreaterEqual(fresh.estimate_ms(client.monotonic()), boundary)

    def test_a_late_wake_runs_exactly_one_round_without_waiting(self):
        scheduler, client = self.scheduler()
        current = main.fetch_server_time(client)
        boundary = scheduler.next_boundary_ms(current)
        # The program woke up two hours later, so the boundary has passed.
        client.sleep(7200.0)
        self.clock.slept = []
        fresh = scheduler.wait_for_boundary(boundary, current)
        self.assertEqual(self.clock.slept, [])
        self.assertGreaterEqual(fresh.estimate_ms(client.monotonic()), boundary)

    def test_a_slow_round_does_not_shift_the_schedule(self):
        scheduler, client = self.scheduler()
        current = main.fetch_server_time(client)
        # The round overran the boundary it started in.
        client.sleep(1900.0)
        boundary = scheduler.next_boundary_ms(current)
        self.assertEqual(boundary, 1796122800000)

    def test_a_missed_boundary_is_skipped_and_never_replayed(self):
        scheduler, client = self.scheduler()
        current = main.fetch_server_time(client)
        first = scheduler.next_boundary_ms(current)
        client.sleep(1800.0)
        second = scheduler.next_boundary_ms(current)
        self.assertEqual(second, first + 1800000)

    # -- the startup synchronisation --------------------------------------

    def test_the_startup_read_is_outside_the_counted_round_requests(self):
        session = FakeTimeSession(self.clock)
        scheduler, client = self.scheduler(self.client(session))
        current = scheduler.synchronize()
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(current.server_time_ms, 1796119200000)

    def test_the_startup_read_is_retried_every_sixty_seconds(self):
        import requests

        session = FakeTimeSession(
            self.clock,
            error=requests.exceptions.ConnectionError("network not ready"),
            failures=2,
        )
        scheduler, client = self.scheduler(self.client(session))
        current = scheduler.synchronize()
        self.assertEqual(current.server_time_ms, 1796119320000)
        self.assertEqual(len(self.clock.slept), 2)
        self.assertEqual(self.clock.slept, [60.0, 60.0])
        self.assertEqual(len(session.calls), 3)

    def test_the_startup_read_waits_out_a_stored_rate_limit(self):
        """A rate limit is honoured by the client, not by a delay of its own."""

        class ClockedSession(FakeSession):
            """Answers the time endpoint with the current clock value."""

            def __init__(self, clock, first):
                super().__init__([first])
                self.clock = clock

            def get(self, url, params=None, timeout=None):
                self.calls.append({"url": url, "params": params, "timeout": timeout})
                if not self.responses:
                    return FakeResponse(payload={"serverTime": self.clock.server_ms})
                answer = self.responses.pop(0)
                if isinstance(answer, BaseException):
                    raise answer
                return answer

        session = ClockedSession(
            self.clock, FakeResponse(status_code=429, headers={"Retry-After": "30"})
        )
        client = self.client(session)
        scheduler = main.BinanceTimeScheduler(client, self.setup.events)
        current = scheduler.synchronize()
        self.assertEqual(current.server_time_ms, 1796119230000)
        self.assertEqual(len(session.calls), 2)
        # The client waits out the stored deadline before the next request.
        self.assertEqual(self.clock.slept, [30.0])

    def test_a_rate_limit_without_a_retry_after_does_not_spin(self):
        """Without a valid header no delay is invented, but the loop waits."""
        session = FakeSession(
            [
                FakeResponse(status_code=429),
                FakeResponse(payload={"serverTime": 1796119260000}),
            ]
        )
        client = self.client(session)
        scheduler = main.BinanceTimeScheduler(client, self.setup.events)
        current = scheduler.synchronize()
        self.assertEqual(current.server_time_ms, 1796119260000)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(self.clock.slept, [60.0])

    def test_the_startup_read_does_not_retry_a_halt(self):
        session = FakeTimeSession(self.clock)
        client = self.client(session)
        client.get = _raise_halt
        scheduler = main.BinanceTimeScheduler(client, self.setup.events)
        with self.assertRaises(main.BinanceHalt):
            scheduler.synchronize()
        self.assertEqual(self.clock.slept, [])

    # -- the two modes ----------------------------------------------------

    def test_the_one_shot_mode_reads_the_time_immediately(self):
        session = FakeTimeSession(self.clock)
        client = self.client(session)
        context = main.RunContext(
            options=main.RunOptions(once=True),
            settings=self.settings,
            secrets=self.secrets,
            events=self.setup.events,
            store=self.store,
            binance=client,
        )
        original = main.run_round
        recorded = {}

        def record(context, binance_time):
            recorded["time"] = binance_time
            return main.EXIT_CODE_SUCCESS

        main.run_round = record
        self.addCleanup(lambda: setattr(main, "run_round", original))
        main.run_once(context)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(recorded["time"].server_time_ms, 1796119200000)
        self.assertEqual(self.clock.slept, [])

    def test_the_one_shot_mode_does_not_wait_for_a_boundary(self):
        session = FakeTimeSession(self.clock)
        client = self.client(session)
        context = main.RunContext(
            options=main.RunOptions(once=True),
            settings=self.settings,
            secrets=self.secrets,
            events=self.setup.events,
            store=self.store,
            binance=client,
        )
        original = main.run_round
        main.run_round = lambda context, binance_time: main.EXIT_CODE_SUCCESS
        self.addCleanup(lambda: setattr(main, "run_round", original))
        main.run_once(context)
        self.assertEqual(self.clock.slept, [])

    def test_the_one_shot_mode_cancels_when_the_time_is_unusable(self):
        session = FakeTimeSession(self.clock, payload={"serverTime": 0})
        client = self.client(session)
        context = main.RunContext(
            options=main.RunOptions(once=True),
            settings=self.settings,
            secrets=self.secrets,
            events=self.setup.events,
            store=self.store,
            binance=client,
        )
        self.assertEqual(
            main.run_once(context), main.EXIT_CODE_RUNTIME_FAILURE
        )
        self.assertEqual(len(session.calls), 1)

    def test_the_routine_mode_waits_for_the_first_boundary(self):
        session = FakeTimeSession(self.clock)
        client = self.client(session)
        context = main.RunContext(
            options=main.RunOptions(once=False),
            settings=self.settings,
            secrets=self.secrets,
            events=self.setup.events,
            store=self.store,
            binance=client,
        )
        original = main.run_round
        rounds = []

        def record(context, binance_time):
            rounds.append(binance_time)
            raise RoundLimitReached()

        main.run_round = record
        self.addCleanup(lambda: setattr(main, "run_round", original))
        with self.assertRaises(RoundLimitReached):
            main.run_routine(context)
        self.assertEqual(len(rounds), 1)
        # One startup read, then the read after the wait to the boundary.
        self.assertEqual(len(session.calls), 2)
        self.assertAlmostEqual(self.clock.slept[0], 1800.0, places=3)

    def test_the_routine_mode_continues_after_a_cancelled_round(self):
        session = FakeTimeSession(self.clock)
        client = self.client(session)
        context = main.RunContext(
            options=main.RunOptions(once=False),
            settings=self.settings,
            secrets=self.secrets,
            events=self.setup.events,
            store=self.store,
            binance=client,
        )
        original = main.run_round
        rounds = []

        def record(context, binance_time):
            rounds.append(binance_time)
            if len(rounds) == 1:
                return main.EXIT_CODE_RUNTIME_FAILURE
            raise RoundLimitReached()

        main.run_round = record
        self.addCleanup(lambda: setattr(main, "run_round", original))
        with self.assertRaises(RoundLimitReached):
            main.run_routine(context)
        self.assertEqual(len(rounds), 2)

    def test_the_routine_mode_reads_the_time_again_after_a_failed_wait(self):
        """A stale time anchor is replaced before the next boundary."""
        session = FakeTimeSession(self.clock)
        client = self.client(session)
        context = main.RunContext(
            options=main.RunOptions(once=False),
            settings=self.settings,
            secrets=self.secrets,
            events=self.setup.events,
            store=self.store,
            binance=client,
        )
        original = main.run_round
        original_wait = main.BinanceTimeScheduler.wait_for_boundary
        waits = []

        def fail_once(self, boundary_ms, current):
            waits.append(boundary_ms)
            if len(waits) == 1:
                raise main.ServerTimeError("server_time_missing")
            return original_wait(self, boundary_ms, current)

        main.BinanceTimeScheduler.wait_for_boundary = fail_once
        main.run_round = lambda context, binance_time: (_ for _ in ()).throw(
            RoundLimitReached()
        )
        self.addCleanup(lambda: setattr(main, "run_round", original))
        self.addCleanup(
            lambda: setattr(main.BinanceTimeScheduler, "wait_for_boundary", original_wait)
        )
        with self.assertRaises(RoundLimitReached):
            main.run_routine(context)
        self.assertEqual(len(waits), 2)

    def test_the_routine_mode_survives_a_failed_delivery(self):
        """A round that ends in a failed delivery is logged and the loop moves on."""
        session = FakeTimeSession(self.clock)
        client = self.client(session)
        context = main.RunContext(
            options=main.RunOptions(once=False),
            settings=self.settings,
            secrets=self.secrets,
            events=self.setup.events,
            store=self.store,
            binance=client,
        )
        original = main.run_round
        rounds = []

        def record(context, binance_time):
            rounds.append(binance_time)
            if len(rounds) == 1:
                return main.EXIT_CODE_RUNTIME_FAILURE
            raise RoundLimitReached()

        main.run_round = record
        self.addCleanup(lambda: setattr(main, "run_round", original))
        with self.assertRaises(RoundLimitReached):
            main.run_routine(context)
        self.assertEqual(len(rounds), 2)

    def test_a_stored_rate_limit_resumes_at_the_first_boundary_not_earlier(self):
        """A 429 wait that crosses a 30-minute boundary is waited out, and the
        next round starts at the first boundary not earlier than the deadline."""
        session = FakeTimeSession(self.clock)
        client = self.client(session)
        context = main.RunContext(
            options=main.RunOptions(once=False),
            settings=self.settings,
            secrets=self.secrets,
            events=self.setup.events,
            store=self.store,
            binance=client,
        )
        # The stored deadline is 30 seconds after the first 30-minute boundary
        # (1796121000000 = 10:30). The client waits it out before the next
        # request, so the next round starts at the boundary that follows the
        # deadline (1796122800000 = 11:00).
        deadline = self.clock.utc_now() + timedelta(minutes=30, seconds=30)
        self.store.replace(next_fetch_not_before_utc=deadline)
        deadline_ms = int(deadline.timestamp() * 1000)
        expected_boundary = 1796122800000
        original = main.run_round
        rounds = []

        def record(context, binance_time):
            rounds.append(binance_time)
            raise RoundLimitReached()

        main.run_round = record
        self.addCleanup(lambda: setattr(main, "run_round", original))
        with self.assertRaises(RoundLimitReached):
            main.run_routine(context)
        # Exactly one round runs, and its server time is anchored at the
        # boundary that follows the stored deadline.
        self.assertEqual(len(rounds), 1)
        # The round is anchored at the boundary that follows the stored
        # deadline: the client waits out the deadline before the next request,
        # and the scheduler then targets the first boundary after the fresh
        # estimate, which is the boundary after the deadline.
        self.assertEqual(rounds[0].server_time_ms, expected_boundary)

def _raise_rate_limited(endpoint, params=None):
    raise main.BinanceRateLimited("binance_rate_limited", 30)


def _raise_halt(endpoint, params=None):
    raise main.BinanceHalt("binance_418_halt")


def exchange_info_symbol(
    symbol="BTCUSDT",
    contract_type="PERPETUAL",
    status="TRADING",
    base_asset="BTC",
    quote_asset="USDT",
    margin_asset="USDT",
    tick_size="0.00100000",
    filters=None,
    **overrides,
):
    """Build one symbol entry of a contract catalogue answer."""
    entry = {
        "symbol": symbol,
        "contractType": contract_type,
        "status": status,
        "baseAsset": base_asset,
        "quoteAsset": quote_asset,
        "marginAsset": margin_asset,
        "filters": (
            filters
            if filters is not None
            else [{"filterType": "PRICE_FILTER", "tickSize": tick_size}]
        ),
    }
    entry.update(overrides)
    return entry


def ticker_entry(
    symbol="BTCUSDT",
    last_price="64000.12",
    price_change_percent="2.345",
    quote_volume="123456789.12",
    open_time=1796115600000,
    close_time=1796119200000,
    **overrides,
):
    """Build one ticker record of a market summary answer."""
    entry = {
        "symbol": symbol,
        "lastPrice": last_price,
        "priceChangePercent": price_change_percent,
        "quoteVolume": quote_volume,
        "openTime": open_time,
        "closeTime": close_time,
    }
    entry.update(overrides)
    return entry


class ContractCatalogueTests(unittest.TestCase):
    """The contract catalogue is fetched once and filtered strictly."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)

        self.settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=7,
            excluded_assets=("USDC", "FDUSD"),
        )
        self.secrets = main.Secrets(
            telegram_bot_token="123456789:AAH0aVeryLongTokenValue_0123456789",
            telegram_chat_id="-1001234567890",
        )
        self.setup = main.configure_logging(
            self.settings, self.secrets, self.directory / "logs", console=False
        )
        self.addCleanup(self.remove_handlers)
        self.state_path = self.directory / "state.json"
        self.store = main.RuntimeStateStore(
            path=self.state_path, state=main.RuntimeState()
        )
        main.write_state(self.state_path, self.store.state)

    def remove_handlers(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()
        main._ACTIVE_REDACTOR = None

    def client(self, session):
        return main.BinanceClient(
            self.settings,
            self.store,
            self.setup.events,
            session=session,
            monotonic=lambda: 1000.0,
            utc_now=lambda: datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            sleep=lambda seconds: None,
        )

    # -- the request ------------------------------------------------------

    def test_the_catalogue_is_fetched_once_from_the_exchange_info_endpoint(self):
        session = FakeSession([FakeResponse(payload={"symbols": []})])
        with self.assertRaises(main.ContractListError):
            main.fetch_eligible_contracts(self.client(session), ("USDC",))
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(
            session.calls[0]["url"], "https://fapi.binance.com/fapi/v1/exchangeInfo"
        )

    def test_no_symbol_parameter_is_sent(self):
        session = FakeSession([FakeResponse(payload={"symbols": []})])
        with self.assertRaises(main.ContractListError):
            main.fetch_eligible_contracts(self.client(session), ("USDC",))
        self.assertIsNone(session.calls[0]["params"])

    def test_an_unusable_answer_cancels_the_round(self):
        session = FakeSession([FakeResponse(payload={"symbols": []})])
        client = self.client(session)
        with self.assertRaises(main.ContractListError):
            main.fetch_eligible_contracts(client, ("USDC",))
        with self.assertRaises(main.ContractListError):
            client.get("/fapi/v1/ticker/24hr")
        self.assertEqual(len(session.calls), 1)

    # -- the eligibility --------------------------------------------------

    def test_a_perpetual_usdt_contract_is_eligible(self):
        payload = {"symbols": [exchange_info_symbol()]}
        contracts = main.parse_exchange_info(payload, ("USDC",))
        self.assertEqual(len(contracts), 1)
        self.assertEqual(contracts[0].symbol, "BTCUSDT")
        self.assertEqual(contracts[0].base_asset, "BTC")
        self.assertEqual(contracts[0].tick_size, main.Decimal("0.00100000"))

    def test_a_non_perpetual_contract_type_is_excluded(self):
        payload = {"symbols": [exchange_info_symbol(contract_type="CURRENT_QUARTER")]}
        self.assertEqual(main.parse_exchange_info(payload, ("USDC",)), ())

    def test_a_tradifi_perpetual_contract_is_excluded(self):
        payload = {"symbols": [exchange_info_symbol(contract_type="TRADIFI_PERPETUAL")]}
        self.assertEqual(main.parse_exchange_info(payload, ("USDC",)), ())

    def test_a_contract_that_is_not_trading_is_excluded(self):
        payload = {"symbols": [exchange_info_symbol(status="BREAK")]}
        self.assertEqual(main.parse_exchange_info(payload, ("USDC",)), ())

    def test_a_contract_not_quoted_in_usdt_is_excluded(self):
        payload = {"symbols": [exchange_info_symbol(quote_asset="USDC")]}
        self.assertEqual(main.parse_exchange_info(payload, ("USDC",)), ())

    def test_a_contract_not_margined_in_usdt_is_excluded(self):
        payload = {"symbols": [exchange_info_symbol(margin_asset="BUSD")]}
        self.assertEqual(main.parse_exchange_info(payload, ("USDC",)), ())

    def test_an_excluded_base_asset_is_removed(self):
        payload = {
            "symbols": [
                exchange_info_symbol(symbol="BTCUSDT", base_asset="BTC"),
                exchange_info_symbol(symbol="USDCUSDT", base_asset="USDC"),
            ]
        }
        contracts = main.parse_exchange_info(payload, ("USDC",))
        self.assertEqual([contract.symbol for contract in contracts], ["BTCUSDT"])

    def test_the_exclusion_comparison_is_normalized_to_uppercase(self):
        payload = {
            "symbols": [exchange_info_symbol(symbol="USDCUSDT", base_asset="usdc")]
        }
        contracts = main.parse_exchange_info(payload, (" usdc ",))
        self.assertEqual(contracts, ())

    def test_the_eligibility_is_recalculated_from_every_answer(self):
        first = {"symbols": [exchange_info_symbol(symbol="BTCUSDT")]}
        second = {
            "symbols": [
                exchange_info_symbol(symbol="BTCUSDT"),
                exchange_info_symbol(symbol="ETHUSDT", base_asset="ETH"),
            ]
        }
        self.assertEqual(len(main.parse_exchange_info(first, ("USDC",))), 1)
        self.assertEqual(len(main.parse_exchange_info(second, ("USDC",))), 2)

    # -- the identity of a contract ---------------------------------------

    def test_a_duplicated_symbol_identity_cancels_the_round(self):
        payload = {
            "symbols": [
                exchange_info_symbol(symbol="BTCUSDT"),
                exchange_info_symbol(symbol="BTCUSDT", base_asset="ETH"),
            ]
        }
        with self.assertRaises(main.ContractListError) as caught:
            main.parse_exchange_info(payload, ("USDC",))
        self.assertEqual(
            caught.exception.reason, "exchange_info_duplicate_symbol_identity"
        )

    def test_an_empty_symbol_identity_cancels_the_round(self):
        payload = {"symbols": [exchange_info_symbol(symbol="")]}
        with self.assertRaises(main.ContractListError) as caught:
            main.parse_exchange_info(payload, ("USDC",))
        self.assertEqual(caught.exception.reason, "exchange_info_empty_symbol_identity")

    # -- the tick size ----------------------------------------------------

    def test_a_missing_price_filter_cancels_the_round(self):
        payload = {"symbols": [exchange_info_symbol(filters=[])]}
        with self.assertRaises(main.ContractListError) as caught:
            main.parse_exchange_info(payload, ("USDC",))
        self.assertEqual(caught.exception.reason, "exchange_info_price_filter_count")

    def test_a_missing_filters_field_cancels_the_round(self):
        entry = exchange_info_symbol()
        entry.pop("filters")
        with self.assertRaises(main.ContractListError) as caught:
            main.parse_exchange_info({"symbols": [entry]}, ("USDC",))
        self.assertEqual(caught.exception.reason, "exchange_info_invalid_filters")

    def test_a_duplicated_price_filter_cancels_the_round(self):
        filters = [
            {"filterType": "PRICE_FILTER", "tickSize": "0.00100000"},
            {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
        ]
        payload = {"symbols": [exchange_info_symbol(filters=filters)]}
        with self.assertRaises(main.ContractListError) as caught:
            main.parse_exchange_info(payload, ("USDC",))
        self.assertEqual(caught.exception.reason, "exchange_info_price_filter_count")

    def test_a_missing_tick_size_cancels_the_round(self):
        filters = [{"filterType": "PRICE_FILTER"}]
        payload = {"symbols": [exchange_info_symbol(filters=filters)]}
        with self.assertRaises(main.ContractListError) as caught:
            main.parse_exchange_info(payload, ("USDC",))
        self.assertEqual(caught.exception.reason, "exchange_info_invalid_tick_size")

    def test_a_malformed_tick_size_cancels_the_round(self):
        payload = {"symbols": [exchange_info_symbol(tick_size="not a number")]}
        with self.assertRaises(main.ContractListError) as caught:
            main.parse_exchange_info(payload, ("USDC",))
        self.assertEqual(caught.exception.reason, "exchange_info_invalid_tick_size")

    def test_a_zero_tick_size_cancels_the_round(self):
        payload = {"symbols": [exchange_info_symbol(tick_size="0")]}
        with self.assertRaises(main.ContractListError):
            main.parse_exchange_info(payload, ("USDC",))

    def test_a_negative_tick_size_cancels_the_round(self):
        payload = {"symbols": [exchange_info_symbol(tick_size="-0.001")]}
        with self.assertRaises(main.ContractListError):
            main.parse_exchange_info(payload, ("USDC",))

    def test_a_non_finite_tick_size_cancels_the_round(self):
        payload = {"symbols": [exchange_info_symbol(tick_size="Infinity")]}
        with self.assertRaises(main.ContractListError):
            main.parse_exchange_info(payload, ("USDC",))

    def test_a_tick_size_as_a_float_cancels_the_round(self):
        payload = {"symbols": [exchange_info_symbol(tick_size=0.001)]}
        with self.assertRaises(main.ContractListError):
            main.parse_exchange_info(payload, ("USDC",))

    def test_the_price_precision_is_never_used_instead_of_the_tick_size(self):
        payload = {
            "symbols": [
                exchange_info_symbol(
                    tick_size="0.00100000", pricePrecision=8
                )
            ]
        }
        contracts = main.parse_exchange_info(payload, ("USDC",))
        self.assertEqual(contracts[0].tick_size, main.Decimal("0.00100000"))

    # -- the shape of the answer ------------------------------------------

    def test_an_answer_that_is_not_an_object_cancels_the_round(self):
        with self.assertRaises(main.ContractListError) as caught:
            main.parse_exchange_info([], ("USDC",))
        self.assertEqual(caught.exception.reason, "exchange_info_invalid_payload")

    def test_a_missing_symbols_array_cancels_the_round(self):
        with self.assertRaises(main.ContractListError) as caught:
            main.parse_exchange_info({"timezone": "UTC"}, ("USDC",))
        self.assertEqual(caught.exception.reason, "exchange_info_missing_symbols")

    def test_an_empty_symbols_array_cancels_the_round(self):
        with self.assertRaises(main.ContractListError) as caught:
            main.parse_exchange_info({"symbols": []}, ("USDC",))
        self.assertEqual(caught.exception.reason, "exchange_info_empty_symbols")

    def test_an_incomplete_symbol_entry_cancels_the_round(self):
        entry = exchange_info_symbol()
        entry.pop("marginAsset")
        with self.assertRaises(main.ContractListError) as caught:
            main.parse_exchange_info({"symbols": [entry]}, ("USDC",))
        self.assertEqual(
            caught.exception.reason, "exchange_info_incomplete_symbol_entry"
        )

    def test_a_symbol_entry_that_is_not_an_object_cancels_the_round(self):
        with self.assertRaises(main.ContractListError):
            main.parse_exchange_info({"symbols": ["BTCUSDT"]}, ("USDC",))

    # -- the round --------------------------------------------------------

    def context(self, session):
        return main.RunContext(
            options=main.RunOptions(once=True),
            settings=self.settings,
            secrets=self.secrets,
            events=self.setup.events,
            store=self.store,
            binance=self.client(session),
        )

    def test_the_round_fetches_the_catalogue_after_the_official_time(self):
        session = FakeSession(
            [
                FakeResponse(payload={"serverTime": 1796119200000}),
                FakeResponse(payload={"symbols": [exchange_info_symbol()]}),
                FakeResponse(payload=[ticker_entry()]),
            ]
        )
        context = self.context(session)
        main.run_once(context)
        self.assertEqual(
            [call["url"] for call in session.calls],
            [
                "https://fapi.binance.com/fapi/v1/time",
                "https://fapi.binance.com/fapi/v1/exchangeInfo",
                "https://fapi.binance.com/fapi/v1/ticker/24hr",
            ],
        )

    def test_the_round_cancels_when_the_catalogue_is_unusable(self):
        session = FakeSession(
            [
                FakeResponse(payload={"serverTime": 1796119200000}),
                FakeResponse(payload={"symbols": []}),
            ]
        )
        context = self.context(session)
        self.assertEqual(
            main.run_round(context, main.BinanceTime(1796119200000, 1000.0)),
            main.EXIT_CODE_RUNTIME_FAILURE,
        )


class MarketSummaryTests(unittest.TestCase):
    """The whole market summary is fetched once and joined with the catalogue."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)

        self.settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=7,
            excluded_assets=("USDC",),
        )
        self.secrets = main.Secrets(
            telegram_bot_token="123456789:AAH0aVeryLongTokenValue_0123456789",
            telegram_chat_id="-1001234567890",
        )
        self.setup = main.configure_logging(
            self.settings, self.secrets, self.directory / "logs", console=False
        )
        self.addCleanup(self.remove_handlers)
        self.state_path = self.directory / "state.json"
        self.store = main.RuntimeStateStore(
            path=self.state_path, state=main.RuntimeState()
        )
        main.write_state(self.state_path, self.store.state)

    def remove_handlers(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()
        main._ACTIVE_REDACTOR = None

    def client(self, session):
        return main.BinanceClient(
            self.settings,
            self.store,
            self.setup.events,
            session=session,
            monotonic=lambda: 1000.0,
            utc_now=lambda: datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            sleep=lambda seconds: None,
        )

    def contracts(self, *symbols):
        return tuple(
            main.EligibleContract(
                symbol=symbol,
                base_asset=symbol[:-4],
                tick_size=main.Decimal("0.00100000"),
            )
            for symbol in symbols
        )

    def context(self, session):
        return main.RunContext(
            options=main.RunOptions(once=True),
            settings=self.settings,
            secrets=self.secrets,
            events=self.setup.events,
            store=self.store,
            binance=self.client(session),
        )

    # -- the request ------------------------------------------------------

    def test_the_summary_is_fetched_once_from_the_ticker_endpoint(self):
        session = FakeSession([FakeResponse(payload=[ticker_entry()])])
        main.fetch_market_snapshot(self.client(session), self.contracts("BTCUSDT"))
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(
            session.calls[0]["url"], "https://fapi.binance.com/fapi/v1/ticker/24hr"
        )

    def test_no_symbol_parameter_is_sent(self):
        session = FakeSession([FakeResponse(payload=[ticker_entry()])])
        main.fetch_market_snapshot(self.client(session), self.contracts("BTCUSDT"))
        self.assertIsNone(session.calls[0]["params"])

    def test_an_unusable_answer_cancels_the_round(self):
        session = FakeSession([FakeResponse(payload=[])])
        client = self.client(session)
        with self.assertRaises(main.MarketDataError):
            main.fetch_market_snapshot(client, self.contracts("BTCUSDT"))
        with self.assertRaises(main.MarketDataError):
            client.get("/fapi/v1/ticker/24hr")
        self.assertEqual(len(session.calls), 1)

    def test_an_unreadable_answer_cancels_the_round(self):
        session = FakeSession([FakeResponse(body="not json")])
        client = self.client(session)
        with self.assertRaises(main.BinanceRequestError):
            main.fetch_market_snapshot(client, self.contracts("BTCUSDT"))
        self.assertEqual(len(session.calls), 1)

    # -- the shape of the answer ------------------------------------------

    def test_an_answer_that_is_not_a_list_cancels_the_round(self):
        with self.assertRaises(main.MarketDataError) as caught:
            main.parse_market_snapshot({"symbol": "BTCUSDT"}, self.contracts("BTCUSDT"))
        self.assertEqual(caught.exception.reason, "ticker_invalid_payload")

    def test_an_empty_answer_cancels_the_round(self):
        with self.assertRaises(main.MarketDataError) as caught:
            main.parse_market_snapshot([], self.contracts("BTCUSDT"))
        self.assertEqual(caught.exception.reason, "ticker_empty_payload")

    def test_a_record_that_is_not_an_object_cancels_the_round(self):
        with self.assertRaises(main.MarketDataError) as caught:
            main.parse_market_snapshot(["BTCUSDT"], self.contracts("BTCUSDT"))
        self.assertEqual(caught.exception.reason, "ticker_invalid_entry")

    def test_a_record_without_a_symbol_cancels_the_round(self):
        entry = ticker_entry()
        entry.pop("symbol")
        with self.assertRaises(main.MarketDataError) as caught:
            main.parse_market_snapshot([entry], self.contracts("BTCUSDT"))
        self.assertEqual(caught.exception.reason, "ticker_invalid_symbol_identity")

    def test_a_record_with_an_empty_symbol_cancels_the_round(self):
        with self.assertRaises(main.MarketDataError) as caught:
            main.parse_market_snapshot(
                [ticker_entry(symbol="")], self.contracts("BTCUSDT")
            )
        self.assertEqual(caught.exception.reason, "ticker_invalid_symbol_identity")

    # -- the join ---------------------------------------------------------

    def test_a_duplicated_symbol_cancels_the_round(self):
        payload = [ticker_entry(), ticker_entry()]
        with self.assertRaises(main.MarketDataError) as caught:
            main.parse_market_snapshot(payload, self.contracts("BTCUSDT"))
        self.assertEqual(caught.exception.reason, "ticker_duplicate_symbol_identity")

    def test_a_duplicated_symbol_of_an_ineligible_contract_cancels_the_round(self):
        payload = [ticker_entry(symbol="ETHUSDT"), ticker_entry(symbol="ETHUSDT")]
        with self.assertRaises(main.MarketDataError) as caught:
            main.parse_market_snapshot(payload, self.contracts("BTCUSDT"))
        self.assertEqual(caught.exception.reason, "ticker_duplicate_symbol_identity")

    def test_a_missing_expected_symbol_cancels_the_round(self):
        payload = [ticker_entry(symbol="BTCUSDT")]
        with self.assertRaises(main.MarketDataError) as caught:
            main.parse_market_snapshot(payload, self.contracts("BTCUSDT", "ETHUSDT"))
        self.assertEqual(caught.exception.reason, "ticker_missing_symbol")

    def test_every_eligible_symbol_is_joined(self):
        payload = [
            ticker_entry(symbol="BTCUSDT"),
            ticker_entry(symbol="ETHUSDT"),
        ]
        snapshots = main.parse_market_snapshot(payload, self.contracts("BTCUSDT", "ETHUSDT"))
        self.assertEqual([item.symbol for item in snapshots], ["BTCUSDT", "ETHUSDT"])

    def test_a_record_of_an_ineligible_symbol_is_ignored(self):
        payload = [
            ticker_entry(symbol="BTCUSDT"),
            ticker_entry(symbol="ETHUSDT"),
            ticker_entry(symbol="SOLUSDT"),
        ]
        snapshots = main.parse_market_snapshot(payload, self.contracts("BTCUSDT"))
        self.assertEqual([item.symbol for item in snapshots], ["BTCUSDT"])

    def test_the_values_are_taken_from_the_answer_unchanged(self):
        payload = [
            ticker_entry(
                last_price="64000.12",
                price_change_percent="2.345",
                quote_volume="123456789.12",
                open_time=1796115600000,
                close_time=1796119200000,
            )
        ]
        snapshot = main.parse_market_snapshot(payload, self.contracts("BTCUSDT"))[0]
        self.assertEqual(snapshot.last_price, "64000.12")
        self.assertEqual(snapshot.price_change_percent, "2.345")
        self.assertEqual(snapshot.quote_volume, "123456789.12")
        self.assertEqual(snapshot.open_time, 1796115600000)
        self.assertEqual(snapshot.close_time, 1796119200000)
        self.assertEqual(snapshot.tick_size, main.Decimal("0.00100000"))

    def test_the_data_of_the_round_is_not_taken_from_a_previous_answer(self):
        first = main.parse_market_snapshot(
            [ticker_entry(quote_volume="111")], self.contracts("BTCUSDT")
        )
        second = main.parse_market_snapshot(
            [ticker_entry(quote_volume="222")], self.contracts("BTCUSDT")
        )
        self.assertEqual(first[0].quote_volume, "111")
        self.assertEqual(second[0].quote_volume, "222")

    # -- the request weight -----------------------------------------------

    def test_the_documented_request_weights_are_recorded(self):
        self.assertEqual(main.REQUEST_WEIGHTS[main.SERVER_TIME_ENDPOINT], 1)
        self.assertEqual(main.REQUEST_WEIGHTS[main.EXCHANGE_INFO_ENDPOINT], 1)
        self.assertEqual(main.REQUEST_WEIGHTS[main.TICKER_24H_ENDPOINT], 40)
        self.assertEqual(main.ROUND_REQUEST_WEIGHT, 42)

    # -- the round --------------------------------------------------------

    def test_a_normal_round_uses_exactly_three_requests(self):
        session = FakeSession(
            [
                FakeResponse(payload={"serverTime": 1796119200000}),
                FakeResponse(payload={"symbols": [exchange_info_symbol()]}),
                FakeResponse(payload=[ticker_entry()]),
            ]
        )
        context = self.context(session)
        main.run_once(context)
        self.assertEqual(len(session.calls), 3)

    def test_the_round_cancels_when_the_summary_is_unusable(self):
        session = FakeSession(
            [
                FakeResponse(payload={"symbols": [exchange_info_symbol()]}),
                FakeResponse(payload={"symbol": "BTCUSDT"}),
            ]
        )
        context = self.context(session)
        self.assertEqual(
            main.run_round(context, main.BinanceTime(1796119200000, 1000.0)),
            main.EXIT_CODE_RUNTIME_FAILURE,
        )
        self.assertEqual(len(session.calls), 2)

    def test_no_later_request_of_a_cancelled_round_is_sent(self):
        session = FakeSession(
            [
                FakeResponse(payload={"symbols": [exchange_info_symbol()]}),
                FakeResponse(payload=[ticker_entry(symbol="ETHUSDT")]),
            ]
        )
        context = self.context(session)
        main.run_round(context, main.BinanceTime(1796119200000, 1000.0))
        self.assertEqual(len(session.calls), 2)


class CandidateSelectionTests(unittest.TestCase):
    """Only contracts with a valid value and enough traded volume are ranked."""

    def setUp(self):
        self.minimum = main.Decimal(20000000)

    def snapshot(self, **overrides):
        """Build one market summary record for the candidate selection."""
        return main.MarketSnapshot(
            symbol=overrides.pop("symbol", "BTCUSDT"),
            tick_size=main.Decimal("0.00100000"),
            last_price=overrides.pop("last_price", "64000.12"),
            price_change_percent=overrides.pop("price_change_percent", "2.345"),
            quote_volume=overrides.pop("quote_volume", "123456789.12"),
            open_time=overrides.pop("open_time", 1796115600000),
            close_time=overrides.pop("close_time", 1796119200000),
        )

    def select(self, *snapshots):
        return main.select_ranking_candidates(snapshots, self.minimum)

    # -- the volume threshold ---------------------------------------------

    def test_a_volume_below_the_threshold_is_excluded(self):
        candidates = self.select(self.snapshot(quote_volume="19999999.99"))
        self.assertEqual(candidates, ())

    def test_a_volume_exactly_at_the_threshold_is_accepted(self):
        candidates = self.select(self.snapshot(quote_volume="20000000"))
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].quote_volume, main.Decimal("20000000"))

    def test_a_volume_above_the_threshold_is_accepted(self):
        candidates = self.select(self.snapshot(quote_volume="20000000.01"))
        self.assertEqual(len(candidates), 1)

    def test_the_threshold_is_compared_as_a_decimal(self):
        # As a floating point number this value is exactly the threshold,
        # so a float comparison would accept it. The decimal comparison keeps
        # it below the threshold.
        candidates = main.select_ranking_candidates(
            [self.snapshot(quote_volume="19999999.999999999999")], self.minimum
        )
        self.assertEqual(candidates, ())

    def test_a_volume_just_above_the_threshold_stays_accepted(self):
        candidates = main.select_ranking_candidates(
            [self.snapshot(quote_volume="20000000.000000000001")], self.minimum
        )
        self.assertEqual(len(candidates), 1)

    # -- the traded value --------------------------------------------------

    def test_a_zero_volume_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(quote_volume="0")), ())

    def test_a_negative_volume_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(quote_volume="-1")), ())

    def test_an_empty_volume_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(quote_volume="")), ())

    def test_a_malformed_volume_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(quote_volume="not a number")), ())

    def test_a_non_finite_volume_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(quote_volume="NaN")), ())
        self.assertEqual(self.select(self.snapshot(quote_volume="Infinity")), ())
        self.assertEqual(self.select(self.snapshot(quote_volume="-Infinity")), ())

    def test_a_volume_as_a_float_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(quote_volume=20000000.5)), ())

    def test_a_volume_as_a_boolean_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(quote_volume=True)), ())

    def test_a_missing_volume_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(quote_volume=None)), ())

    # -- the last price ----------------------------------------------------

    def test_a_zero_price_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(last_price="0")), ())

    def test_a_negative_price_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(last_price="-1.5")), ())

    def test_a_malformed_price_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(last_price="abc")), ())

    def test_a_non_finite_price_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(last_price="NaN")), ())

    def test_a_missing_price_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(last_price=None)), ())

    # -- the price change --------------------------------------------------

    def test_a_malformed_price_change_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(price_change_percent="x")), ())

    def test_a_non_finite_price_change_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(price_change_percent="Infinity")), ())

    def test_a_missing_price_change_is_excluded(self):
        self.assertEqual(self.select(self.snapshot(price_change_percent=None)), ())

    def test_a_zero_price_change_is_accepted(self):
        candidates = self.select(self.snapshot(price_change_percent="0"))
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].price_change_percent, main.Decimal("0"))

    def test_a_negative_price_change_is_accepted(self):
        candidates = self.select(self.snapshot(price_change_percent="-12.5"))
        self.assertEqual(len(candidates), 1)
        self.assertEqual(
            candidates[0].price_change_percent, main.Decimal("-12.5")
        )

    # -- the result --------------------------------------------------------

    def test_the_candidate_keeps_the_unchanged_values(self):
        candidates = self.select(self.snapshot())
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate.symbol, "BTCUSDT")
        self.assertEqual(candidate.tick_size, main.Decimal("0.00100000"))
        self.assertEqual(candidate.last_price, main.Decimal("64000.12"))
        self.assertEqual(candidate.price_change_percent, main.Decimal("2.345"))
        self.assertEqual(candidate.quote_volume, main.Decimal("123456789.12"))

    def test_only_the_usable_contracts_remain(self):
        candidates = self.select(
            self.snapshot(symbol="A", quote_volume="20000000"),
            self.snapshot(symbol="B", quote_volume="1"),
            self.snapshot(symbol="C", last_price="0"),
            self.snapshot(symbol="D", price_change_percent="x"),
            self.snapshot(symbol="E", quote_volume="30000000"),
        )
        self.assertEqual([item.symbol for item in candidates], ["A", "E"])

    def test_an_unusable_contract_never_cancels_the_round(self):
        candidates = self.select(
            self.snapshot(symbol="A", quote_volume="20000000"),
            self.snapshot(symbol="B", quote_volume="not a number"),
        )
        self.assertEqual([item.symbol for item in candidates], ["A"])

    def test_no_float_is_used_for_the_comparison(self):
        candidates = main.select_ranking_candidates(
            [self.snapshot(quote_volume="20000000.0000000000000000001")], self.minimum
        )
        self.assertEqual(len(candidates), 1)
        self.assertEqual(
            candidates[0].quote_volume, main.Decimal("20000000.0000000000000000001")
        )

    def test_the_values_are_decimals(self):
        candidates = self.select(self.snapshot())
        self.assertIsInstance(candidates[0].quote_volume, main.Decimal)
        self.assertIsInstance(candidates[0].last_price, main.Decimal)
        self.assertIsInstance(candidates[0].price_change_percent, main.Decimal)

    def test_the_candidates_of_a_round_are_logged(self):
        session = FakeSession(
            [
                FakeResponse(payload={"serverTime": 1796119200000}),
                FakeResponse(payload={"symbols": [exchange_info_symbol()]}),
                FakeResponse(payload=[ticker_entry()]),
            ]
        )
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=7,
            excluded_assets=("USDC",),
        )
        secrets = main.Secrets(
            telegram_bot_token="123456789:AAH0aVeryLongTokenValue_0123456789",
            telegram_chat_id="-1001234567890",
        )
        setup = main.configure_logging(
            settings, secrets, Path(directory.name) / "logs", console=False
        )
        self.addCleanup(setup.file_handler.close)
        store = main.RuntimeStateStore(
            path=Path(directory.name) / "state.json", state=main.RuntimeState()
        )
        main.write_state(Path(directory.name) / "state.json", store.state)
        client = main.BinanceClient(
            settings,
            store,
            setup.events,
            session=session,
            monotonic=lambda: 1000.0,
            utc_now=lambda: datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            sleep=lambda seconds: None,
        )
        context = main.RunContext(
            options=main.RunOptions(once=True),
            settings=settings,
            secrets=secrets,
            events=setup.events,
            store=store,
            binance=client,
        )
        main.run_once(context)
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
        content = (Path(directory.name) / "logs" / "market-monitor.log").read_text(
            encoding="utf-8"
        )
        self.assertIn("filtered pairs", content)
        self.assertIn("count=1", content)
        self.assertIn("excluded=0", content)

    def test_an_unusable_value_does_not_cancel_the_round(self):
        session = FakeSession(
            [
                FakeResponse(payload={"symbols": [exchange_info_symbol()]}),
                FakeResponse(payload=[ticker_entry(quote_volume="not a number")]),
            ]
        )
        settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=7,
            excluded_assets=("USDC",),
        )
        secrets = main.Secrets(
            telegram_bot_token="123456789:AAH0aVeryLongTokenValue_0123456789",
            telegram_chat_id="-1001234567890",
        )
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        setup = main.configure_logging(
            settings, secrets, Path(directory.name) / "logs", console=False
        )
        self.addCleanup(setup.file_handler.close)
        store = main.RuntimeStateStore(
            path=Path(directory.name) / "state.json", state=main.RuntimeState()
        )
        main.write_state(Path(directory.name) / "state.json", store.state)
        client = main.BinanceClient(
            settings,
            store,
            setup.events,
            session=session,
            monotonic=lambda: 1000.0,
            utc_now=lambda: datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            sleep=lambda seconds: None,
        )
        context = main.RunContext(
            options=main.RunOptions(once=True),
            settings=settings,
            secrets=secrets,
            events=setup.events,
            store=store,
            binance=client,
        )
        main.run_round(context, main.BinanceTime(1796119200000, 1000.0))
        # The round sent both of its requests and was not cancelled by the
        # unusable value of the single contract.
        self.assertEqual(len(session.calls), 2)
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
        content = (Path(directory.name) / "logs" / "market-monitor.log").read_text(
            encoding="utf-8"
        )
        self.assertIn("count=0", content)
        self.assertIn("excluded=1", content)


class SnapshotFreshnessTests(unittest.TestCase):
    """The market summary of the candidates must satisfy the freshness bound."""

    # 2026-12-01T10:00:00Z in milliseconds.
    ESTIMATE_MS = 1796119200000

    def setUp(self):
        self.minimum = main.Decimal(20000000)

    def snapshot(self, symbol="BTCUSDT", open_time=None, close_time=None, **overrides):
        """Build one market summary record for the freshness check."""
        if open_time is None:
            open_time = self.ESTIMATE_MS - 3600000
        if close_time is None:
            close_time = self.ESTIMATE_MS
        return main.MarketSnapshot(
            symbol=symbol,
            tick_size=main.Decimal("0.00100000"),
            last_price=overrides.pop("last_price", "64000.12"),
            price_change_percent=overrides.pop("price_change_percent", "2.345"),
            quote_volume=overrides.pop("quote_volume", "123456789.12"),
            open_time=open_time,
            close_time=close_time,
        )

    def candidates(self, *snapshots):
        return main.select_ranking_candidates(snapshots, self.minimum)

    def check(self, snapshots, candidates, estimate_ms=None, max_age_minutes=5):
        return main.check_snapshot_freshness(
            snapshots,
            candidates,
            self.ESTIMATE_MS if estimate_ms is None else estimate_ms,
            max_age_minutes,
        )

    # -- the bound ---------------------------------------------------------

    def test_an_age_exactly_at_the_bound_is_accepted(self):
        snapshots = [self.snapshot(close_time=self.ESTIMATE_MS - 300000)]
        freshness = self.check(snapshots, self.candidates(*snapshots))
        self.assertEqual(freshness.maximum_age_ms, 300000)

    def test_an_age_just_over_the_bound_cancels_the_round(self):
        snapshots = [self.snapshot(close_time=self.ESTIMATE_MS - 300001)]
        with self.assertRaises(main.FreshnessError) as caught:
            self.check(snapshots, self.candidates(*snapshots))
        self.assertEqual(caught.exception.reason, "snapshot_data_too_old")

    def test_the_bound_follows_the_configured_limit(self):
        snapshots = [self.snapshot(close_time=self.ESTIMATE_MS - 60001)]
        with self.assertRaises(main.FreshnessError):
            self.check(snapshots, self.candidates(*snapshots), max_age_minutes=1)
        freshness = self.check(
            snapshots, self.candidates(*snapshots), max_age_minutes=5
        )
        self.assertEqual(freshness.maximum_age_ms, 60001)

    def test_the_bound_is_the_configured_number_of_minutes(self):
        snapshots = [self.snapshot(close_time=self.ESTIMATE_MS - 120001)]
        with self.assertRaises(main.FreshnessError):
            self.check(snapshots, self.candidates(*snapshots), max_age_minutes=2)
        freshness = self.check(
            snapshots, self.candidates(*snapshots), max_age_minutes=3
        )
        self.assertEqual(freshness.maximum_age_ms, 120001)

    # -- the future tolerance ----------------------------------------------

    def test_a_close_time_inside_the_future_tolerance_is_accepted(self):
        snapshots = [self.snapshot(close_time=self.ESTIMATE_MS + 1000)]
        freshness = self.check(snapshots, self.candidates(*snapshots))
        self.assertEqual(freshness.minimum_age_ms, -1000)

    def test_a_close_time_beyond_the_future_tolerance_cancels_the_round(self):
        snapshots = [self.snapshot(close_time=self.ESTIMATE_MS + 1001)]
        with self.assertRaises(main.FreshnessError) as caught:
            self.check(snapshots, self.candidates(*snapshots))
        self.assertEqual(caught.exception.reason, "snapshot_data_in_future")

    def test_the_future_tolerance_is_a_code_constant(self):
        self.assertEqual(main.CLOCK_SKEW_TOLERANCE_MS, 1000)

    # -- the timestamps ----------------------------------------------------

    def test_a_missing_open_time_cancels_the_round(self):
        snapshots = [self.snapshot(open_time=None)]
        snapshots[0] = main.MarketSnapshot(
            symbol="BTCUSDT",
            tick_size=main.Decimal("0.00100000"),
            last_price="64000.12",
            price_change_percent="2.345",
            quote_volume="123456789.12",
            open_time=None,
            close_time=self.ESTIMATE_MS,
        )
        with self.assertRaises(main.FreshnessError) as caught:
            self.check(snapshots, self.candidates(*snapshots))
        self.assertEqual(caught.exception.reason, "snapshot_invalid_timestamp")

    def test_a_missing_close_time_cancels_the_round(self):
        snapshot = main.MarketSnapshot(
            symbol="BTCUSDT",
            tick_size=main.Decimal("0.00100000"),
            last_price="64000.12",
            price_change_percent="2.345",
            quote_volume="123456789.12",
            open_time=self.ESTIMATE_MS - 3600000,
            close_time=None,
        )
        with self.assertRaises(main.FreshnessError) as caught:
            self.check([snapshot], self.candidates(snapshot))
        self.assertEqual(caught.exception.reason, "snapshot_invalid_timestamp")

    def test_a_boolean_timestamp_cancels_the_round(self):
        snapshot = main.MarketSnapshot(
            symbol="BTCUSDT",
            tick_size=main.Decimal("0.00100000"),
            last_price="64000.12",
            price_change_percent="2.345",
            quote_volume="123456789.12",
            open_time=self.ESTIMATE_MS - 3600000,
            close_time=True,
        )
        with self.assertRaises(main.FreshnessError):
            self.check([snapshot], self.candidates(snapshot))

    def test_a_float_timestamp_cancels_the_round(self):
        snapshot = main.MarketSnapshot(
            symbol="BTCUSDT",
            tick_size=main.Decimal("0.00100000"),
            last_price="64000.12",
            price_change_percent="2.345",
            quote_volume="123456789.12",
            open_time=self.ESTIMATE_MS - 3600000,
            close_time=float(self.ESTIMATE_MS),
        )
        with self.assertRaises(main.FreshnessError):
            self.check([snapshot], self.candidates(snapshot))

    def test_a_text_timestamp_cancels_the_round(self):
        snapshot = main.MarketSnapshot(
            symbol="BTCUSDT",
            tick_size=main.Decimal("0.00100000"),
            last_price="64000.12",
            price_change_percent="2.345",
            quote_volume="123456789.12",
            open_time=self.ESTIMATE_MS - 3600000,
            close_time=str(self.ESTIMATE_MS),
        )
        with self.assertRaises(main.FreshnessError):
            self.check([snapshot], self.candidates(snapshot))

    def test_a_negative_timestamp_cancels_the_round(self):
        snapshot = main.MarketSnapshot(
            symbol="BTCUSDT",
            tick_size=main.Decimal("0.00100000"),
            last_price="64000.12",
            price_change_percent="2.345",
            quote_volume="123456789.12",
            open_time=-1,
            close_time=self.ESTIMATE_MS,
        )
        with self.assertRaises(main.FreshnessError):
            self.check([snapshot], self.candidates(snapshot))

    def test_an_open_time_after_the_close_time_cancels_the_round(self):
        snapshot = self.snapshot(
            open_time=self.ESTIMATE_MS + 1, close_time=self.ESTIMATE_MS
        )
        with self.assertRaises(main.FreshnessError) as caught:
            self.check([snapshot], self.candidates(snapshot))
        self.assertEqual(caught.exception.reason, "snapshot_invalid_timestamp")

    def test_an_open_time_equal_to_the_close_time_is_accepted(self):
        snapshot = self.snapshot(
            open_time=self.ESTIMATE_MS, close_time=self.ESTIMATE_MS
        )
        freshness = self.check([snapshot], self.candidates(snapshot))
        self.assertEqual(freshness.maximum_age_ms, 0)

    # -- the scope ---------------------------------------------------------

    def test_a_stale_contract_that_is_not_a_candidate_does_not_cancel_the_round(self):
        fresh = self.snapshot(symbol="BTCUSDT", close_time=self.ESTIMATE_MS)
        stale = self.snapshot(
            symbol="ETHUSDT",
            close_time=self.ESTIMATE_MS - 3600000,
            quote_volume="1",
        )
        snapshots = [fresh, stale]
        candidates = self.candidates(fresh, stale)
        # The stale record is removed by the volume filter, so it is not a
        # candidate and never reaches the freshness check.
        self.assertEqual([item.symbol for item in candidates], ["BTCUSDT"])
        freshness = self.check(snapshots, candidates)
        self.assertEqual(freshness.maximum_age_ms, 0)

    def test_only_the_candidates_are_checked(self):
        fresh = self.snapshot(symbol="BTCUSDT", close_time=self.ESTIMATE_MS)
        invalid = main.MarketSnapshot(
            symbol="ETHUSDT",
            tick_size=main.Decimal("0.00100000"),
            last_price="64000.12",
            price_change_percent="2.345",
            quote_volume="123456789.12",
            open_time=None,
            close_time=None,
        )
        candidates = self.candidates(fresh)
        freshness = self.check([fresh, invalid], candidates)
        self.assertEqual(freshness.maximum_age_ms, 0)

    # -- the recorded ages -------------------------------------------------

    def test_the_smallest_the_largest_and_the_median_age_are_recorded(self):
        snapshots = [
            self.snapshot(symbol="A", close_time=self.ESTIMATE_MS - 1000),
            self.snapshot(symbol="B", close_time=self.ESTIMATE_MS - 2000),
            self.snapshot(symbol="C", close_time=self.ESTIMATE_MS - 3000),
        ]
        freshness = self.check(snapshots, self.candidates(*snapshots))
        self.assertEqual(freshness.minimum_age_ms, 1000)
        self.assertEqual(freshness.maximum_age_ms, 3000)
        self.assertEqual(freshness.median_age_ms, 2000.0)

    def test_the_median_of_an_even_number_of_ages_is_the_middle(self):
        snapshots = [
            self.snapshot(symbol="A", close_time=self.ESTIMATE_MS - 1000),
            self.snapshot(symbol="B", close_time=self.ESTIMATE_MS - 2000),
            self.snapshot(symbol="C", close_time=self.ESTIMATE_MS - 3000),
            self.snapshot(symbol="D", close_time=self.ESTIMATE_MS - 4000),
        ]
        freshness = self.check(snapshots, self.candidates(*snapshots))
        self.assertEqual(freshness.median_age_ms, 2500.0)

    # -- the estimate ------------------------------------------------------

    def test_the_wall_clock_of_the_computer_is_never_read(self):
        original = main.datetime
        main.datetime = NoWallClock
        self.addCleanup(lambda: setattr(main, "datetime", original))
        snapshots = [self.snapshot(close_time=self.ESTIMATE_MS)]
        freshness = self.check(snapshots, self.candidates(*snapshots))
        self.assertEqual(freshness.maximum_age_ms, 0)

    def test_the_estimate_is_the_server_time_plus_the_monotonic_time(self):
        current = main.BinanceTime(server_time_ms=1000, received_monotonic=100.0)
        snapshots = [self.snapshot(open_time=0, close_time=1000)]
        candidates = self.candidates(*snapshots)
        freshness = main.check_snapshot_freshness(
            snapshots, candidates, current.estimate_ms(100.5), 5
        )
        self.assertEqual(freshness.maximum_age_ms, 500)


class FreshnessInTheRoundTests(unittest.TestCase):
    """The round checks the freshness of the summary of the current round."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)
        self.settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=7,
            excluded_assets=("USDC",),
        )
        self.secrets = main.Secrets(
            telegram_bot_token="123456789:AAH0aVeryLongTokenValue_0123456789",
            telegram_chat_id="-1001234567890",
        )
        self.setup = main.configure_logging(
            self.settings, self.secrets, self.directory / "logs", console=False
        )
        self.addCleanup(self.remove_handlers)
        self.store = main.RuntimeStateStore(
            path=self.directory / "state.json", state=main.RuntimeState()
        )
        main.write_state(self.directory / "state.json", self.store.state)

    def remove_handlers(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()
        main._ACTIVE_REDACTOR = None

    def round_with(
        self,
        *entries,
        server_time=1796119200000,
        monotonic=1000.0,
        time_received_monotonic=None,
    ):
        """Run one round against the given ticker records.

        ``time_received_monotonic`` is the moment the official time of the
        round was received. It is earlier than the moment the market summary
        arrives, exactly like in a real round.
        """
        session = FakeSession(
            [
                FakeResponse(payload={"symbols": [exchange_info_symbol()]}),
                FakeResponse(payload=list(entries)),
            ]
        )
        client = main.BinanceClient(
            self.settings,
            self.store,
            self.setup.events,
            session=session,
            monotonic=lambda: monotonic,
            utc_now=lambda: datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            sleep=lambda seconds: None,
        )
        context = main.RunContext(
            options=main.RunOptions(once=True),
            settings=self.settings,
            secrets=self.secrets,
            events=self.setup.events,
            store=self.store,
            binance=client,
        )
        code = main.run_round(
            context,
            main.BinanceTime(
                server_time,
                monotonic if time_received_monotonic is None else time_received_monotonic,
            ),
        )
        return code, session

    def log_content(self):
        self.remove_handlers()
        return (self.directory / "logs" / "market-monitor.log").read_text(
            encoding="utf-8"
        )

    def test_a_fresh_summary_passes_the_check(self):
        code, session = self.round_with(
            ticker_entry(close_time=1796119200000)
        )
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(code, main.EXIT_CODE_RUNTIME_FAILURE)
        content = self.log_content()
        self.assertIn("snapshot freshness", content)
        self.assertIn("min_age_ms=0", content)

    def test_a_stale_summary_cancels_the_round(self):
        code, session = self.round_with(
            ticker_entry(close_time=1796119200000 - 300001)
        )
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(code, main.EXIT_CODE_RUNTIME_FAILURE)
        content = self.log_content()
        self.assertIn("round cancelled", content)
        self.assertIn("snapshot_data_too_old", content)

    def test_an_unreadable_timestamp_cancels_the_round(self):
        code, session = self.round_with(ticker_entry(close_time=None))
        self.assertEqual(code, main.EXIT_CODE_RUNTIME_FAILURE)
        content = self.log_content()
        self.assertIn("snapshot_invalid_timestamp", content)

    def test_a_summary_in_the_future_cancels_the_round(self):
        code, session = self.round_with(
            ticker_entry(close_time=1796119200000 + 1001)
        )
        content = self.log_content()
        self.assertIn("snapshot_data_in_future", content)

    def test_the_estimate_uses_the_moment_the_summary_arrived(self):
        # The official time was received one second of monotonic time before
        # the market summary arrived, so the estimate is one second newer
        # than the server time and a close time equal to the server time is
        # already one second in the past.
        code, session = self.round_with(
            ticker_entry(close_time=1796119200000),
            time_received_monotonic=999.0,
        )
        content = self.log_content()
        self.assertIn("min_age_ms=1000", content)

    def test_the_estimate_grows_with_the_elapsed_monotonic_time(self):
        # The official time was received two seconds of monotonic time before
        # the market summary arrived, so the estimate is two seconds newer
        # than the server time.
        code, session = self.round_with(
            ticker_entry(close_time=1796119200000),
            time_received_monotonic=998.0,
        )
        content = self.log_content()
        self.assertIn("min_age_ms=2000", content)


class RankingTests(unittest.TestCase):
    """The five strongest and the five weakest contracts are selected."""

    def candidate(self, symbol, change, price="64000.12", volume="123456789.12"):
        """Build one ranking candidate."""
        return main.RankingCandidate(
            symbol=symbol,
            tick_size=main.Decimal("0.00100000"),
            last_price=main.Decimal(price),
            price_change_percent=main.Decimal(change),
            quote_volume=main.Decimal(volume),
        )

    def candidates(self, changes):
        """Build the candidates of a round from a symbol to change mapping."""
        return [
            self.candidate(symbol, change)
            for symbol, change in changes
        ]

    # -- the selection -----------------------------------------------------

    def test_the_five_highest_changes_form_the_strongest_group(self):
        ranking = main.rank_candidates(
            self.candidates(
                [
                    ("A", "1"),
                    ("B", "10"),
                    ("C", "5"),
                    ("D", "9"),
                    ("E", "8"),
                    ("F", "7"),
                    ("G", "6"),
                    ("H", "3"),
                    ("I", "2"),
                    ("J", "0"),
                    ("K", "-1"),
                ]
            )
        )
        self.assertEqual(
            [candidate.symbol for candidate in ranking.strongest],
            ["B", "D", "E", "F", "G"],
        )

    def test_the_five_lowest_changes_form_the_weakest_group(self):
        ranking = main.rank_candidates(
            self.candidates(
                [
                    ("A", "1"),
                    ("B", "10"),
                    ("C", "5"),
                    ("D", "9"),
                    ("E", "8"),
                    ("F", "7"),
                    ("G", "6"),
                    ("H", "3"),
                    ("I", "2"),
                    ("J", "0"),
                    ("K", "-1"),
                ]
            )
        )
        self.assertEqual(
            [candidate.symbol for candidate in ranking.weakest],
            ["K", "J", "A", "I", "H"],
        )

    def test_the_strongest_group_is_ordered_from_high_to_low(self):
        ranking = main.rank_candidates(
            self.candidates([("S%02d" % index, str(index)) for index in range(12)])
        )
        changes = [candidate.price_change_percent for candidate in ranking.strongest]
        self.assertEqual(changes, sorted(changes, reverse=True))

    def test_the_weakest_group_is_ordered_from_low_to_high(self):
        ranking = main.rank_candidates(
            self.candidates([("S%02d" % index, str(index)) for index in range(12)])
        )
        changes = [candidate.price_change_percent for candidate in ranking.weakest]
        self.assertEqual(changes, sorted(changes))

    def test_no_symbol_appears_in_both_groups(self):
        ranking = main.rank_candidates(
            self.candidates([("S%02d" % index, str(index)) for index in range(12)])
        )
        strongest = {candidate.symbol for candidate in ranking.strongest}
        weakest = {candidate.symbol for candidate in ranking.weakest}
        self.assertEqual(strongest & weakest, set())

    def test_no_symbol_appears_twice_in_a_group(self):
        ranking = main.rank_candidates(
            self.candidates([("S%02d" % index, str(index)) for index in range(12)])
        )
        for group in (ranking.strongest, ranking.weakest):
            symbols = [candidate.symbol for candidate in group]
            self.assertEqual(len(symbols), len(set(symbols)))

    def test_a_symbol_is_never_ranked_twice_when_it_is_repeated(self):
        ranking = main.rank_candidates(
            self.candidates(
                [
                    ("A", "1"),
                    ("B", "10"),
                    ("C", "5"),
                    ("D", "9"),
                    ("E", "8"),
                    ("F", "7"),
                    ("G", "6"),
                    ("H", "3"),
                    ("I", "2"),
                    ("J", "0"),
                    ("A", "1"),
                ]
            )
        )
        symbols = [candidate.symbol for candidate in ranking.strongest]
        symbols += [candidate.symbol for candidate in ranking.weakest]
        self.assertEqual(len(symbols), len(set(symbols)))

    # -- the tie ordering --------------------------------------------------

    def test_equal_changes_are_ordered_alphabetically(self):
        ranking = main.rank_candidates(
            self.candidates(
                [
                    ("CCC", "5"),
                    ("AAA", "5"),
                    ("BBB", "5"),
                    ("DDD", "4"),
                    ("EEE", "3"),
                    ("FFF", "2"),
                    ("GGG", "1"),
                    ("HHH", "0"),
                    ("III", "-1"),
                    ("JJJ", "-2"),
                    ("KKK", "-3"),
                ]
            )
        )
        self.assertEqual(
            [candidate.symbol for candidate in ranking.strongest],
            ["AAA", "BBB", "CCC", "DDD", "EEE"],
        )
        self.assertEqual(
            [candidate.symbol for candidate in ranking.weakest],
            ["KKK", "JJJ", "III", "HHH", "GGG"],
        )

    def test_the_tie_order_uses_the_uppercase_symbol(self):
        # Ordered by the raw symbol, "ABD" would come before "abc" because
        # the uppercase letters sort first. Ordered by the uppercase form,
        # "abc" comes first, so the order never depends on the case as the
        # exchange sent it.
        ranking = main.rank_candidates(
            self.candidates(
                [
                    ("abc", "5"),
                    ("ABD", "5"),
                    ("AAA", "5"),
                    ("BBB", "5"),
                    ("CCC", "5"),
                    ("DDD", "5"),
                    ("EEE", "5"),
                    ("FFF", "5"),
                    ("GGG", "5"),
                    ("HHH", "5"),
                ]
            )
        )
        self.assertEqual(
            [candidate.symbol for candidate in ranking.strongest],
            ["AAA", "abc", "ABD", "BBB", "CCC"],
        )

    # -- the minimum number of contracts -----------------------------------

    def test_exactly_ten_contracts_are_ranked(self):
        ranking = main.rank_candidates(
            self.candidates([("S%02d" % index, str(index)) for index in range(10)])
        )
        self.assertEqual(len(ranking.strongest), 5)
        self.assertEqual(len(ranking.weakest), 5)

    def test_fewer_than_ten_contracts_cancel_the_round(self):
        with self.assertRaises(main.RankingError) as raised:
            main.rank_candidates(
                self.candidates([("S%02d" % index, str(index)) for index in range(9)])
            )
        self.assertEqual(raised.exception.reason, "insufficient_ranked_pairs")

    def test_nine_distinct_symbols_cancel_the_round_even_with_a_repeated_one(self):
        candidates = self.candidates(
            [("S%02d" % index, str(index)) for index in range(9)]
        )
        candidates.append(candidates[0])
        with self.assertRaises(main.RankingError):
            main.rank_candidates(candidates)

    def test_the_cancellation_reason_carries_the_counts(self):
        with self.assertRaises(main.RankingError) as raised:
            main.rank_candidates(self.candidates([("A", "1")]))
        self.assertIn("count=1", raised.exception.detail)
        self.assertIn("required=10", raised.exception.detail)

    # -- the values --------------------------------------------------------

    def test_the_ranking_keeps_the_unrounded_decimal_values(self):
        candidate = self.candidate("A", "1.23456789")
        ranking = main.rank_candidates(
            self.candidates([("S%02d" % index, str(index)) for index in range(9)])
            + [candidate]
        )
        strongest = {entry.symbol: entry for entry in ranking.strongest}
        weakest = {entry.symbol: entry for entry in ranking.weakest}
        found = strongest.get("A") or weakest.get("A")
        self.assertEqual(found.price_change_percent, main.Decimal("1.23456789"))
        self.assertEqual(found.last_price, main.Decimal("64000.12"))
        self.assertEqual(found.quote_volume, main.Decimal("123456789.12"))
        self.assertEqual(found.tick_size, main.Decimal("0.00100000"))

    def test_the_ranking_is_stable_whatever_order_the_candidates_arrive_in(self):
        ordered = self.candidates([("S%02d" % index, str(index)) for index in range(12)])
        reversed_order = list(reversed(ordered))
        first = main.rank_candidates(ordered)
        second = main.rank_candidates(reversed_order)
        self.assertEqual(first.strongest, second.strongest)
        self.assertEqual(first.weakest, second.weakest)

    def test_the_ranking_is_recomputed_the_same_way_for_the_same_candidates(self):
        candidates = self.candidates(
            [("S%02d" % index, str(index)) for index in range(12)]
        )
        first = main.rank_candidates(candidates)
        second = main.rank_candidates(candidates)
        self.assertEqual(first, second)


class RankingInTheRoundTests(unittest.TestCase):
    """The round ranks the candidates of the current round."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)
        self.settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=7,
            excluded_assets=("USDC",),
        )
        self.secrets = main.Secrets(
            telegram_bot_token="123456789:AAH0aVeryLongTokenValue_0123456789",
            telegram_chat_id="-1001234567890",
        )
        self.setup = main.configure_logging(
            self.settings, self.secrets, self.directory / "logs", console=False
        )
        self.addCleanup(self.remove_handlers)
        self.store = main.RuntimeStateStore(
            path=self.directory / "state.json", state=main.RuntimeState()
        )
        main.write_state(self.directory / "state.json", self.store.state)

    def remove_handlers(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()
        main._ACTIVE_REDACTOR = None

    def round_with(self, *entries):
        """Run one round against the given ticker records."""
        session = FakeSession(
            [
                FakeResponse(
                    payload={
                        "symbols": [
                            exchange_info_symbol(symbol=entry["symbol"]) for entry in entries
                        ]
                    }
                ),
                FakeResponse(payload=list(entries)),
            ]
        )
        client = main.BinanceClient(
            self.settings,
            self.store,
            self.setup.events,
            session=session,
            monotonic=lambda: 1000.0,
            utc_now=lambda: datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            sleep=lambda seconds: None,
        )
        context = main.RunContext(
            options=main.RunOptions(once=True),
            settings=self.settings,
            secrets=self.secrets,
            events=self.setup.events,
            store=self.store,
            binance=client,
            telegram_session=delivered_telegram_session(),
        )
        code = main.run_round(context, main.BinanceTime(1796119200000, 1000.0))
        return code, session

    def log_content(self):
        self.remove_handlers()
        return (self.directory / "logs" / "market-monitor.log").read_text(
            encoding="utf-8"
        )

    def entries(self, count):
        """Build ticker records with a distinct change for every contract."""
        return [
            ticker_entry(
                symbol="S%02dUSDT" % index,
                price_change_percent=str(index),
                quote_volume="20000000",
                close_time=1796119200000,
            )
            for index in range(count)
        ]

    def test_a_round_with_ten_contracts_is_ranked(self):
        code, session = self.round_with(*self.entries(10))
        self.assertEqual(len(session.calls), 2)
        content = self.log_content()
        self.assertIn("group=strongest", content)
        self.assertIn("group=weakest", content)
        self.assertIn("symbol=S09USDT", content)
        self.assertIn("symbol=S00USDT", content)

    def test_a_round_with_nine_contracts_cancels_the_round(self):
        code, session = self.round_with(*self.entries(9))
        self.assertEqual(len(session.calls), 2)
        content = self.log_content()
        self.assertIn("round cancelled", content)
        self.assertIn("insufficient_ranked_pairs", content)
        self.assertNotIn("group=strongest", content)

    def test_the_round_sends_no_later_request_after_the_cancellation(self):
        code, session = self.round_with(*self.entries(9))
        self.assertEqual(len(session.calls), 2)


class ReportBuilderTests(unittest.TestCase):
    """The report of a round is built deterministically from the ranking."""

    def candidate(
        self,
        symbol="BTCUSDT",
        change="2.345",
        price="64000.12",
        volume="123456789.12",
        tick_size="0.00100000",
    ):
        """Build one candidate for the report."""
        return main.RankingCandidate(
            symbol=symbol,
            tick_size=main.Decimal(tick_size),
            last_price=main.Decimal(price),
            price_change_percent=main.Decimal(change),
            quote_volume=main.Decimal(volume),
        )

    def ranking(self, strongest=None, weakest=None):
        """Build a ranking of two groups."""
        return main.MarketRanking(
            strongest=tuple(strongest if strongest is not None else []),
            weakest=tuple(weakest if weakest is not None else []),
        )

    def group(self, count, prefix="S"):
        """Build a group of candidates with a distinct change each."""
        return [
            self.candidate(
                symbol="%s%02dUSDT" % (prefix, index),
                change=str(index),
                price="100",
                volume="20000000",
            )
            for index in range(count)
        ]

    # -- the header ---------------------------------------------------------

    def test_the_header_carries_the_indonesian_month_name(self):
        self.assertEqual(
            main.format_report_timestamp(datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)),
            "01 Desember 2026 | 00:00 UTC",
        )

    def test_every_month_has_a_fixed_indonesian_name(self):
        names = [
            "Januari",
            "Februari",
            "Maret",
            "April",
            "Mei",
            "Juni",
            "Juli",
            "Agustus",
            "September",
            "Oktober",
            "November",
            "Desember",
        ]
        self.assertEqual(list(main.INDONESIAN_MONTH_NAMES), names)
        for index, name in enumerate(names, start=1):
            moment = datetime(2026, index, 15, 8, 30, tzinfo=timezone.utc)
            self.assertEqual(
                main.format_report_timestamp(moment),
                "15 %s 2026 | 08:30 UTC" % name,
            )

    def test_the_header_uses_the_day_with_two_digits(self):
        self.assertEqual(
            main.format_report_timestamp(datetime(2026, 3, 7, 5, 4, tzinfo=timezone.utc)),
            "07 Maret 2026 | 05:04 UTC",
        )

    def test_a_naive_reference_time_is_rejected(self):
        with self.assertRaises(main.ReportError):
            main.format_report_timestamp(datetime(2026, 12, 1, 0, 0))

    def test_a_non_utc_reference_time_is_rejected(self):
        with self.assertRaises(main.ReportError):
            main.format_report_timestamp(
                datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc).astimezone(
                    timezone.utc
                ).replace(tzinfo=None)
            )

    # -- the price scale ----------------------------------------------------

    def test_the_price_scale_comes_from_the_normalized_tick_size(self):
        self.assertEqual(main.price_display_scale(main.Decimal("0.00100000")), 3)
        self.assertEqual(main.price_display_scale(main.Decimal("10.00000000")), 0)
        self.assertEqual(main.price_display_scale(main.Decimal("0.01")), 2)
        self.assertEqual(main.price_display_scale(main.Decimal("1")), 0)

    def test_a_price_is_shown_with_the_scale_of_the_tick_size(self):
        self.assertEqual(
            main.format_price(main.Decimal("64000.12"), main.Decimal("0.00100000")),
            "64000.120",
        )
        self.assertEqual(
            main.format_price(main.Decimal("64000.12"), main.Decimal("10.00000000")),
            "64000",
        )
        self.assertEqual(
            main.format_price(main.Decimal("64000.12"), main.Decimal("0.01")),
            "64000.12",
        )

    def test_the_price_is_rounded_half_up(self):
        self.assertEqual(
            main.format_price(main.Decimal("1.005"), main.Decimal("0.001")),
            "1.005",
        )
        self.assertEqual(
            main.format_price(main.Decimal("1.0005"), main.Decimal("0.001")),
            "1.001",
        )

    # -- the percentage -----------------------------------------------------

    def test_a_positive_change_carries_an_explicit_plus(self):
        self.assertEqual(main.format_percentage(main.Decimal("2.345")), "+2.3%")

    def test_a_negative_change_carries_a_minus(self):
        self.assertEqual(main.format_percentage(main.Decimal("-3.21")), "-3.2%")

    def test_a_change_that_rounds_to_zero_has_no_sign(self):
        self.assertEqual(main.format_percentage(main.Decimal("-0.04")), "0.0%")
        self.assertEqual(main.format_percentage(main.Decimal("0.04")), "0.0%")
        self.assertEqual(main.format_percentage(main.Decimal("-0.0")), "0.0%")

    def test_a_change_is_rounded_half_up_to_one_decimal(self):
        self.assertEqual(main.format_percentage(main.Decimal("2.35")), "+2.4%")
        self.assertEqual(main.format_percentage(main.Decimal("2.25")), "+2.3%")

    # -- the traded value ---------------------------------------------------

    def test_the_traded_value_uses_a_comma_and_two_decimals(self):
        self.assertEqual(
            main.format_quote_volume(main.Decimal("1234567.9")),
            "1,234,567.90",
        )
        self.assertEqual(
            main.format_quote_volume(main.Decimal("123456789.12")),
            "123,456,789.12",
        )

    def test_the_traded_value_is_rounded_half_up(self):
        self.assertEqual(
            main.format_quote_volume(main.Decimal("1234567.895")),
            "1,234,567.90",
        )

    def test_a_value_with_more_digits_than_the_decimal_context_is_rendered(self):
        # The default decimal context holds 28 significant digits. A value
        # with more digits than that must not break the report of the round.
        long_value = main.Decimal("1" * 40 + ".5")
        self.assertEqual(
            main.format_quote_volume(long_value),
            "1,111,111,111,111,111,111,111,111,111,111,111,111,111.50",
        )
        self.assertEqual(
            main.format_price(long_value, main.Decimal("0.00000001")),
            "1" * 40 + ".50000000",
        )

    # -- the layout ---------------------------------------------------------

    def test_the_report_follows_the_fixed_template(self):
        message = main.build_report(
            self.ranking(strongest=self.group(5), weakest=self.group(5, "W")),
            datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        )
        lines = message.split("\n")
        self.assertEqual(lines[0], "📊 LAPORAN PASAR FUTURES BINANCE")
        self.assertEqual(lines[1], "01 Desember 2026 | 00:00 UTC")
        self.assertEqual(lines[2], "")
        self.assertEqual(lines[3], "🚀 5 TERKUAT")
        self.assertEqual(lines[10], "📉 5 TERLEMAH")
        self.assertEqual(
            lines[-1],
            "ℹ️ Catatan: Peringkat menggambarkan perubahan harga 24 jam, "
            "bukan prediksi arah harga berikutnya.",
        )

    def test_the_report_displays_all_ten_contracts(self):
        message = main.build_report(
            self.ranking(strongest=self.group(5), weakest=self.group(5, "W")),
            datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        )
        for index in range(5):
            self.assertIn("S%02dUSDT" % index, message)
            self.assertIn("W%02dUSDT" % index, message)

    def test_every_contract_line_carries_all_the_required_values(self):
        message = main.build_report(
            self.ranking(
                strongest=[
                    self.candidate(
                        symbol="BTCUSDT",
                        change="2.345",
                        price="64000.12",
                        volume="123456789.12",
                    )
                ],
                weakest=[],
            ),
            datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        )
        self.assertIn(
            "▲ 1. BTCUSDT | +2.3% | Harga: 64000.120 USDT | "
            "Volume 24J: 123,456,789.12 USDT",
            message,
        )

    def test_the_report_is_plain_text_without_any_markup(self):
        message = main.build_report(
            self.ranking(strongest=self.group(5), weakest=self.group(5, "W")),
            datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        )
        for marker in ("<b>", "</b>", "*", "_", "`", "["):
            self.assertNotIn(marker, message)

    def test_the_report_carries_the_non_prediction_note(self):
        message = main.build_report(
            self.ranking(strongest=self.group(5), weakest=self.group(5, "W")),
            datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        )
        self.assertIn("bukan prediksi arah harga berikutnya", message)

    def test_the_report_is_built_deterministically(self):
        ranking = self.ranking(strongest=self.group(5), weakest=self.group(5, "W"))
        moment = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            main.build_report(ranking, moment), main.build_report(ranking, moment)
        )

    # -- the length limit ---------------------------------------------------

    def test_a_report_within_the_limit_is_built(self):
        message = main.build_report(
            self.ranking(strongest=self.group(5), weakest=self.group(5, "W")),
            datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        )
        self.assertLessEqual(len(message), main.TELEGRAM_MAX_CHARS)

    def test_a_report_that_exceeds_the_limit_is_never_built(self):
        long_symbols = [
            self.candidate(
                symbol="S" * 200 + str(index),
                change="1.23456789",
                price="1" * 200,
                volume="9" * 200,
                tick_size="0.00000001",
            )
            for index in range(5)
        ]
        with self.assertRaises(main.ReportError) as raised:
            main.build_report(
                self.ranking(strongest=long_symbols, weakest=long_symbols),
                datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(raised.exception.reason, "report_too_long")

    def test_the_limit_is_the_documented_telegram_bound(self):
        self.assertEqual(main.TELEGRAM_MAX_CHARS, 4096)


class ReportInTheRoundTests(unittest.TestCase):
    """The round builds the report of the current round."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)
        self.settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=7,
            excluded_assets=("USDC",),
        )
        self.secrets = main.Secrets(
            telegram_bot_token="123456789:AAH0aVeryLongTokenValue_0123456789",
            telegram_chat_id="-1001234567890",
        )
        self.setup = main.configure_logging(
            self.settings, self.secrets, self.directory / "logs", console=False
        )
        self.addCleanup(self.remove_handlers)
        self.store = main.RuntimeStateStore(
            path=self.directory / "state.json", state=main.RuntimeState()
        )
        main.write_state(self.directory / "state.json", self.store.state)

    def remove_handlers(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()
        main._ACTIVE_REDACTOR = None

    def round_with(self, *entries):
        """Run one round against the given ticker records."""
        session = FakeSession(
            [
                FakeResponse(
                    payload={
                        "symbols": [
                            exchange_info_symbol(symbol=entry["symbol"]) for entry in entries
                        ]
                    }
                ),
                FakeResponse(payload=list(entries)),
            ]
        )
        client = main.BinanceClient(
            self.settings,
            self.store,
            self.setup.events,
            session=session,
            monotonic=lambda: 1000.0,
            utc_now=lambda: datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            sleep=lambda seconds: None,
        )
        context = main.RunContext(
            options=main.RunOptions(once=True),
            settings=self.settings,
            secrets=self.secrets,
            events=self.setup.events,
            store=self.store,
            binance=client,
            telegram_session=delivered_telegram_session(),
        )
        code = main.run_round(context, main.BinanceTime(1796119200000, 1000.0))
        return code, session

    def log_content(self):
        self.remove_handlers()
        return (self.directory / "logs" / "market-monitor.log").read_text(
            encoding="utf-8"
        )

    def entries(self, count):
        """Build ticker records with a distinct change for every contract."""
        return [
            ticker_entry(
                symbol="S%02dUSDT" % index,
                price_change_percent=str(index),
                quote_volume="20000000",
                close_time=1796119200000,
            )
            for index in range(count)
        ]

    def test_the_round_builds_the_report(self):
        self.round_with(*self.entries(10))
        content = self.log_content()
        self.assertIn("report built", content)
        self.assertIn("reference=01 Desember 2026 | 10:00 UTC", content)

    def test_the_report_is_never_written_to_the_log(self):
        self.round_with(*self.entries(10))
        content = self.log_content()
        self.assertNotIn("LAPORAN PASAR FUTURES BINANCE", content)

    def test_a_report_that_breaks_the_limit_cancels_the_round(self):
        # A symbol long enough to push the message beyond the Telegram limit
        # must cancel the round instead of shortening the message.
        entries = [
            ticker_entry(
                symbol="%s%02dUSDT" % ("S" * 400, index),
                price_change_percent=str(index),
                quote_volume="20000000",
                close_time=1796119200000,
            )
            for index in range(10)
        ]
        self.round_with(*entries)
        content = self.log_content()
        self.assertIn("round cancelled", content)
        self.assertIn("report_too_long", content)
        self.assertNotIn("report built", content)


class TelegramPostSession:
    """A stand-in for a requests session that records its POST calls."""

    def __init__(self):
        self.calls = []
        self.results = []

    def add(self, answer):
        self.results.append(answer)

    def post(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        if not self.results:
            raise AssertionError("no answer was prepared for %s" % url)
        answer = self.results.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def delivered_telegram_session():
    """A Telegram stand-in that confirms delivery, so a round never reaches
    the real network."""
    session = TelegramPostSession()
    session.add(FakeResponse(200, {"ok": True, "result": {"message_id": 1}}))
    return session


class TelegramDeliveryTests(unittest.TestCase):
    """The Telegram send records delivery only when Telegram confirms it."""

    BOT_TOKEN = "123456789:AAH0aVeryLongTokenValue_0123456789"
    CHAT_ID = "-1001234567890"

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)

        self.settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=7,
            excluded_assets=("USDC",),
        )
        self.secrets = main.Secrets(
            telegram_bot_token=self.BOT_TOKEN, telegram_chat_id=self.CHAT_ID
        )
        self.log_directory = self.directory / "logs"
        self.setup = main.configure_logging(
            self.settings, self.secrets, self.log_directory, console=False
        )
        self.addCleanup(self.remove_handlers)

    def remove_handlers(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()

    def log_content(self):
        path = self.log_directory / main.LOG_FILE_NAME
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    def send(self, session):
        return main.send_telegram_report(
            "test report", self.settings, self.secrets, self.setup.events, session=session
        )

    def assert_post_call(self, session):
        assert len(session.calls) == 1
        call = session.calls[0]
        self.assertEqual(
            call["url"], "https://api.telegram.org/bot%s/sendMessage" % self.BOT_TOKEN
        )
        self.assertEqual(
            call["json"], {"chat_id": self.CHAT_ID, "text": "test report"}
        )
        self.assertEqual(call["timeout"], self.settings.request_timeout_seconds)

    def test_delivered(self):
        session = TelegramPostSession()
        session.add(FakeResponse(200, {"ok": True, "result": {"message_id": 1}}))
        self.assertEqual(self.send(session), main.DELIVERY_DELIVERED)
        self.assert_post_call(session)
        self.assertIn("DELIVERED", self.log_content())

    def test_malformed_success_is_unconfirmed(self):
        for payload in (
            {"ok": True},
            {"ok": True, "result": None},
            {"ok": "true", "result": {}},
            {"ok": True, "result": "sent"},
        ):
            session = TelegramPostSession()
            session.add(FakeResponse(200, payload))
            self.assertEqual(self.send(session), main.DELIVERY_UNCONFIRMED, payload)
            self.assertIn("UNCONFIRMED", self.log_content())

    def test_http_429_with_retry_after(self):
        session = TelegramPostSession()
        session.add(FakeResponse(429, {"ok": False, "parameters": {"retry_after": 30}}))
        self.assertEqual(self.send(session), main.DELIVERY_REJECTED_RETRYABLE)
        content = self.log_content()
        self.assertIn("REJECTED_RETRYABLE", content)
        self.assertIn("retry_after=30", content)

    def test_http_429_without_retry_after(self):
        session = TelegramPostSession()
        session.add(FakeResponse(429, {"ok": False, "error_code": 429}))
        self.assertEqual(self.send(session), main.DELIVERY_REJECTED_RETRYABLE)
        content = self.log_content()
        self.assertIn("REJECTED_RETRYABLE", content)
        self.assertNotIn("retry_after=", content)

    def test_http_429_with_invalid_retry_after(self):
        for value in (None, 0, -5, 2.5, "soon", True, [30]):
            session = TelegramPostSession()
            session.add(FakeResponse(429, {"ok": False, "parameters": {"retry_after": value}}))
            self.assertEqual(self.send(session), main.DELIVERY_REJECTED_RETRYABLE, value)
            self.assertNotIn("retry_after=", self.log_content())

    def test_wrong_token_is_permanent(self):
        session = TelegramPostSession()
        session.add(FakeResponse(401, {"ok": False, "description": "Unauthorized"}))
        self.assertEqual(self.send(session), main.DELIVERY_REJECTED_PERMANENT)
        self.assertIn("unauthorized", self.log_content())

    def test_unknown_chat_id_is_permanent(self):
        session = TelegramPostSession()
        session.add(
            FakeResponse(400, {"ok": False, "description": "Bad Request: chat not found"})
        )
        self.assertEqual(self.send(session), main.DELIVERY_REJECTED_PERMANENT)
        self.assertIn("chat_not_found", self.log_content())

    def test_blocked_bot_is_permanent(self):
        session = TelegramPostSession()
        session.add(
            FakeResponse(
                403, {"ok": False, "description": "Forbidden: bot was blocked by the user"}
            )
        )
        self.assertEqual(self.send(session), main.DELIVERY_REJECTED_PERMANENT)
        self.assertIn("bot_blocked", self.log_content())

    def test_bad_request_is_permanent(self):
        session = TelegramPostSession()
        session.add(FakeResponse(400, {"ok": False, "description": "Bad Request"}))
        self.assertEqual(self.send(session), main.DELIVERY_REJECTED_PERMANENT)

    def test_connect_timeout_is_not_sent(self):
        import requests

        session = TelegramPostSession()
        session.add(requests.exceptions.ConnectTimeout())
        self.assertEqual(self.send(session), main.DELIVERY_NOT_SENT)
        self.assertIn("NOT_SENT", self.log_content())
        self.assertIn("ConnectTimeout", self.log_content())

    def test_read_timeout_is_unconfirmed(self):
        import requests

        session = TelegramPostSession()
        session.add(requests.exceptions.ReadTimeout())
        self.assertEqual(self.send(session), main.DELIVERY_UNCONFIRMED)
        self.assertIn("UNCONFIRMED", self.log_content())

    def test_reset_after_transmission_is_unconfirmed(self):
        import requests

        session = TelegramPostSession()
        session.add(requests.exceptions.ConnectionError("Connection reset by peer"))
        self.assertEqual(self.send(session), main.DELIVERY_UNCONFIRMED)
        self.assertIn("UNCONFIRMED", self.log_content())

    def test_server_error_is_unconfirmed(self):
        session = TelegramPostSession()
        session.add(FakeResponse(503, {"ok": False, "description": "Service Unavailable"}))
        self.assertEqual(self.send(session), main.DELIVERY_UNCONFIRMED)

    def test_non_json_answer_is_unconfirmed(self):
        session = TelegramPostSession()
        session.add(FakeResponse(200, body="not json"))
        self.assertEqual(self.send(session), main.DELIVERY_UNCONFIRMED)

    def test_no_secret_in_logs(self):
        session = TelegramPostSession()
        session.add(FakeResponse(429, {"ok": False, "parameters": {"retry_after": 30}}))
        self.send(session)
        content = self.log_content()
        self.assertNotIn(self.BOT_TOKEN, content)
        self.assertNotIn(self.CHAT_ID, content)
        self.assertNotIn("api.telegram.org", content)


class TelegramRetryTests(unittest.TestCase):
    """The delivery is retried only when it is safe, and never across the interval."""

    BOT_TOKEN = "123456789:AAH0aVeryLongTokenValue_0123456789"
    CHAT_ID = "-1001234567890"

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)

        self.settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=7,
            excluded_assets=("USDC",),
        )
        self.secrets = main.Secrets(
            telegram_bot_token=self.BOT_TOKEN, telegram_chat_id=self.CHAT_ID
        )
        self.log_directory = self.directory / "logs"
        self.setup = main.configure_logging(
            self.settings, self.secrets, self.log_directory, console=False
        )
        self.addCleanup(self.remove_handlers)

        # A fixed monotonic counter and a recorded list of sleeps, so a test
        # can prove exactly how long the loop waited without a real wait.
        self.monotonic = 1000.0
        self.slept: list = []

    def remove_handlers(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()

    def clock(self):
        return lambda: self.monotonic, self.slept, (lambda seconds: self.slept.append(seconds))

    def deliver(self, session, estimate_ms, delays=None, max_retries=None):
        """Run the retry loop against a prepared Telegram session.

        ``estimate_ms`` is the estimate of the Binance time of the round, in
        milliseconds. When it lies a little before the next 30-minute boundary,
        the ordinary waits still fit; when it lies just before the boundary, a
        long wait would end in the next interval.
        """
        settings = self.settings
        if delays is not None or max_retries is not None:
            settings = dataclasses.replace(
                self.settings,
                retry_delays_seconds=tuple(delays) if delays is not None else self.settings.retry_delays_seconds,
                max_retries=max_retries if max_retries is not None else self.settings.max_retries,
            )
        monotonic_now, slept, sleep = self.clock()
        return main.deliver_telegram_report(
            "test report",
            settings,
            self.secrets,
            self.setup.events,
            estimate_ms,
            session=session,
            monotonic=monotonic_now,
            sleep=sleep,
        ), slept

    def log_content(self):
        path = self.log_directory / main.LOG_FILE_NAME
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    # The estimate is just inside the 30-minute interval, so the ordinary
    # waits still fit. 1796119200000 + 2800s = 10:46:20; next boundary = 11:00.
    ESTIMATE_INSIDE_HOUR = 1796119200000 + 2800 * 1000

    def test_a_connect_timeout_is_retried_then_delivered(self):
        import requests

        session = TelegramPostSession()
        session.add(requests.exceptions.ConnectTimeout())
        session.add(FakeResponse(200, {"ok": True, "result": {"message_id": 1}}))
        outcome, slept = self.deliver(session, self.ESTIMATE_INSIDE_HOUR)
        self.assertEqual(outcome, main.DELIVERY_DELIVERED)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(slept, [5])

    def test_a_429_with_a_larger_retry_after_is_not_shortened(self):
        session = TelegramPostSession()
        session.add(
            FakeResponse(429, {"ok": False, "parameters": {"retry_after": 30}})
        )
        session.add(FakeResponse(200, {"ok": True, "result": {"message_id": 1}}))
        outcome, slept = self.deliver(session, self.ESTIMATE_INSIDE_HOUR)
        self.assertEqual(outcome, main.DELIVERY_DELIVERED)
        self.assertEqual(slept, [30])

    def test_a_429_with_a_smaller_retry_after_uses_the_retry_after(self):
        session = TelegramPostSession()
        session.add(
            FakeResponse(429, {"ok": False, "parameters": {"retry_after": 3}})
        )
        session.add(FakeResponse(200, {"ok": True, "result": {"message_id": 1}}))
        outcome, slept = self.deliver(session, self.ESTIMATE_INSIDE_HOUR)
        self.assertEqual(outcome, main.DELIVERY_DELIVERED)
        self.assertEqual(slept, [3])

    def test_a_429_without_retry_after_uses_the_configured_delay(self):
        session = TelegramPostSession()
        session.add(FakeResponse(429, {"ok": False}))
        session.add(FakeResponse(200, {"ok": True, "result": {"message_id": 1}}))
        outcome, slept = self.deliver(session, self.ESTIMATE_INSIDE_HOUR)
        self.assertEqual(outcome, main.DELIVERY_DELIVERED)
        self.assertEqual(slept, [5])

    def test_a_wrong_token_is_never_retried(self):
        session = TelegramPostSession()
        session.add(FakeResponse(401, {"ok": False, "description": "Unauthorized"}))
        session.add(FakeResponse(200, {"ok": True, "result": {}}))
        outcome, slept = self.deliver(session, self.ESTIMATE_INSIDE_HOUR)
        self.assertEqual(outcome, main.DELIVERY_REJECTED_PERMANENT)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(slept, [])

    def test_an_unknown_chat_id_is_never_retried(self):
        session = TelegramPostSession()
        session.add(
            FakeResponse(400, {"ok": False, "description": "Bad Request: chat not found"})
        )
        session.add(FakeResponse(200, {"ok": True, "result": {}}))
        outcome, slept = self.deliver(session, self.ESTIMATE_INSIDE_HOUR)
        self.assertEqual(outcome, main.DELIVERY_REJECTED_PERMANENT)
        self.assertEqual(len(session.calls), 1)

    def test_an_unconfirmed_outcome_is_never_retried(self):
        session = TelegramPostSession()
        session.add(FakeResponse(503, {"ok": False}))
        session.add(FakeResponse(200, {"ok": True, "result": {}}))
        outcome, slept = self.deliver(session, self.ESTIMATE_INSIDE_HOUR)
        self.assertEqual(outcome, main.DELIVERY_UNCONFIRMED)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(slept, [])

    def test_retries_are_exhausted(self):
        import requests

        session = TelegramPostSession()
        for _ in range(4):
            session.add(requests.exceptions.ConnectTimeout())
        outcome, slept = self.deliver(session, self.ESTIMATE_INSIDE_HOUR)
        self.assertEqual(outcome, main.DELIVERY_FAILED)
        self.assertEqual(len(session.calls), 4)
        self.assertEqual(slept, [5, 10, 20])

    def test_max_retries_zero_makes_no_retry(self):
        import requests

        session = TelegramPostSession()
        session.add(requests.exceptions.ConnectTimeout())
        session.add(FakeResponse(200, {"ok": True, "result": {}}))
        outcome, slept = self.deliver(
            session, self.ESTIMATE_INSIDE_HOUR, max_retries=0
        )
        self.assertEqual(outcome, main.DELIVERY_FAILED)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(slept, [])

    def test_a_wait_beyond_the_interval_is_not_made(self):
        import requests

        # The estimate is just before the next 30-minute boundary (1796122800000
        # = 11:00), so a 20 second wait would end in the next interval and must
        # not be made.
        estimate = 1796122800000 - 10 * 1000
        session = TelegramPostSession()
        for _ in range(4):
            session.add(requests.exceptions.ConnectTimeout())
        outcome, slept = self.deliver(session, estimate)
        self.assertEqual(outcome, main.DELIVERY_FAILED)
        self.assertIn("retry_window_exceeded", self.log_content())
        # A wait that ends exactly on the boundary still belongs to this
        # interval, so 5 and 10 are made; the third wait (20 seconds) would
        # end after the boundary, so it is the one that ends the delivery.
        self.assertEqual(slept, [5, 10])

    def test_a_retry_after_beyond_the_interval_is_not_made(self):
        estimate = 1796122800000 - 5 * 1000
        session = TelegramPostSession()
        session.add(
            FakeResponse(429, {"ok": False, "parameters": {"retry_after": 30}})
        )
        outcome, slept = self.deliver(session, estimate)
        self.assertEqual(outcome, main.DELIVERY_FAILED)
        self.assertIn("retry_window_exceeded", self.log_content())
        self.assertEqual(slept, [])

    def test_the_delays_follow_the_configured_schedule(self):
        import requests

        session = TelegramPostSession()
        for _ in range(4):
            session.add(requests.exceptions.ConnectTimeout())
        outcome, slept = self.deliver(
            session, self.ESTIMATE_INSIDE_HOUR, delays=[7, 9, 11], max_retries=3
        )
        self.assertEqual(slept, [7, 9, 11])

    def test_no_secret_reaches_the_log(self):
        import requests

        session = TelegramPostSession()
        for _ in range(4):
            session.add(requests.exceptions.ConnectTimeout())
        self.deliver(session, self.ESTIMATE_INSIDE_HOUR)
        content = self.log_content()
        self.assertNotIn(self.BOT_TOKEN, content)
        self.assertNotIn(self.CHAT_ID, content)
        self.assertNotIn("api.telegram.org", content)


class RunModeExitCodeTests(unittest.TestCase):
    """The one-shot mode exits 0 only when delivery is confirmed, 1 otherwise."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._directory.name)
        self.addCleanup(self._directory.cleanup)
        self.settings = main.Settings(
            check_interval_minutes=60,
            time_reference="utc",
            min_quote_volume_usdt=main.Decimal(20000000),
            request_timeout_seconds=15,
            max_retries=3,
            retry_delays_seconds=(5, 10, 20),
            max_data_age_minutes=5,
            log_retention_files=7,
            excluded_assets=("USDC",),
        )
        self.secrets = main.Secrets(
            telegram_bot_token="123456789:AAH0aVeryLongTokenValue_0123456789",
            telegram_chat_id="-1001234567890",
        )
        self.setup = main.configure_logging(
            self.settings, self.secrets, self.directory / "logs", console=False
        )
        self.addCleanup(self.remove_handlers)
        self.store = main.RuntimeStateStore(
            path=self.directory / "state.json", state=main.RuntimeState()
        )
        main.write_state(self.directory / "state.json", self.store.state)
        self.clock = FakeClock(1796119200000)

    def remove_handlers(self):
        for handler in list(logging.getLogger().handlers):
            if getattr(handler, "binance_monitor_handler", False):
                logging.getLogger().removeHandler(handler)
                handler.close()
        main._ACTIVE_REDACTOR = None

    def context_with(self, session=None, telegram_session=None):
        """Build a one-shot context with an injectable Binance and Telegram session."""
        the_session = session if session is not None else FakeTimeSession(self.clock)
        client = main.BinanceClient(
            self.settings,
            self.store,
            self.setup.events,
            session=the_session,
            monotonic=self.clock.monotonic_now,
            utc_now=self.clock.utc_now,
            sleep=self.clock.sleep,
        )
        return (
            main.RunContext(
                options=main.RunOptions(once=True),
                settings=self.settings,
                secrets=self.secrets,
                events=self.setup.events,
                store=self.store,
                binance=client,
                telegram_session=telegram_session,
            ),
            client,
            the_session,
        )

    def full_market_session(self):
        """A Binance session that returns 10 valid ticker records.

        The catalogue carries the same ten symbols so the join succeeds.
        """
        symbols = [exchange_info_symbol(symbol="S%02dUSDT" % i) for i in range(10)]
        tickers = [
            ticker_entry(
                symbol="S%02dUSDT" % i,
                price_change_percent=str(i),
                quote_volume="20000000",
                close_time=1796119200000,
            )
            for i in range(10)
        ]
        return FakeSession(
            [
                FakeResponse(payload={"serverTime": 1796119200000}),
                FakeResponse(payload={"symbols": symbols}),
                FakeResponse(payload=tickers),
            ]
        )

    def test_a_delivered_report_exits_zero(self):
        session = self.full_market_session()
        context, _, _ = self.context_with(
            session=session, telegram_session=delivered_telegram_session()
        )
        code = main.run_once(context)
        self.assertEqual(code, main.EXIT_CODE_SUCCESS)
        self.assertEqual(len(session.calls), 3)

    def test_a_failed_delivery_exits_one(self):
        import requests

        session = self.full_market_session()
        telegram = TelegramPostSession()
        telegram.add(FakeResponse(503, {"ok": False}))
        context, _, _ = self.context_with(
            session=session, telegram_session=telegram
        )
        code = main.run_once(context)
        self.assertEqual(code, main.EXIT_CODE_RUNTIME_FAILURE)

    def test_an_unconfirmed_delivery_exits_one(self):
        import requests

        session = self.full_market_session()
        telegram = TelegramPostSession()
        telegram.add(requests.exceptions.ReadTimeout())
        context, _, _ = self.context_with(
            session=session, telegram_session=telegram
        )
        code = main.run_once(context)
        self.assertEqual(code, main.EXIT_CODE_RUNTIME_FAILURE)

    def test_a_cancelled_round_exits_one(self):
        """A round that fails before delivery exits 1, not 0."""
        binance_session = FakeSession(
            [
                FakeResponse(payload={"serverTime": 1796119200000}),
                FakeResponse(payload={"symbols": []}),
            ]
        )
        context, _, _ = self.context_with(
            session=binance_session,
            telegram_session=delivered_telegram_session(),
        )
        code = main.run_once(context)
        self.assertEqual(code, main.EXIT_CODE_RUNTIME_FAILURE)
        # The round is cancelled at the catalogue, so no ticker request is sent.
        self.assertEqual(len(binance_session.calls), 2)


if __name__ == "__main__":
    unittest.main()


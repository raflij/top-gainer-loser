"""Tests for the Binance Futures Market Monitor program.

The tests use only the standard library test facilities and never contact
Binance or Telegram.
"""

import json
import os
import sys
import tempfile
import unittest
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

    def test_check_interval_must_be_sixty(self):
        path = write_settings(self.directory, overrides={"check_interval_minutes": 30})
        with self.assertRaises(main.ConfigurationError):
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
        self.assertEqual(document["excluded_assets"], [])

    def test_shipped_settings_file_is_rejected_because_exclusions_are_empty(self):
        with self.assertRaises(main.ConfigurationError):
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
        self.assertEqual(sorted(secrets_example), ["telegram_bot_token", "telegram_chat_id"])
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


if __name__ == "__main__":
    unittest.main()

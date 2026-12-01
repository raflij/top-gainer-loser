"""Validated configuration, secret loading, and secret redaction for the analyzer."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any, Dict, Mapping, Optional, Tuple
from urllib.parse import urlparse

import main

LOCKED_SL_REFERENCE_PRICE_TYPE = "MARK_PRICE"
LOCKED_LEVERAGE_REFERENCE = 20
LOCKED_MARGIN_MODE_REFERENCE = "CROSS"
LOCKED_AI_MAX_CALLS_PER_ANALYSIS = 2

VALID_AI_AUTH_MODES = frozenset({"x-api-key", "bearer"})
VALID_AI_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
VALID_DEPTH_LIMITS = frozenset({5, 10, 20, 50, 100, 500, 1000})

DEFAULT_MAX_REPORT_AGE_MINUTES = 60
DEFAULT_SIGNAL_VALIDITY_MINUTES = 5
DEFAULT_ANALYSIS_DEADLINE_SECONDS = 90
DEFAULT_MARKET_DATA_TIMEOUT_SECONDS = 25
DEFAULT_MARKET_DATA_MAX_SNAPSHOT_SECONDS = 15
DEFAULT_KLINE_LIMIT_PER_INTERVAL = 30
DEFAULT_DEPTH_LIMIT_SELECTED_SYMBOLS = 20

DEFAULT_AI_API_VERSION = "2023-06-01"
# The analyzer prompt carries the full market snapshot, so the answer budget
# must also cover the reasoning tokens of the adaptive thinking mode. The
# 'high' effort level needs more than the 4096 tokens of a plain answer.
DEFAULT_AI_MAX_TOKENS = 8192
DEFAULT_AI_TIMEOUT_SECONDS = 30
DEFAULT_AI_STRUCTURED_OUTPUT_SUPPORTED = False
DEFAULT_AI_EFFORT = "medium"
DEFAULT_AI_THINKING_ADAPTIVE = True

DEFAULT_TARGET_RR = Decimal("1.5")
DEFAULT_ENTRY_ALLOCATION_SPLIT: Mapping[str, Decimal] = MappingProxyType(
    {"entry_1": Decimal("50"), "entry_2": Decimal("50")}
)

_MIN_ALLOCATION_PCT = Decimal("1.0")
_MAX_ALLOCATION_PCT = Decimal("2.0")
_REQUIRED_SPLIT_KEYS = frozenset({"entry_1", "entry_2"})

_TOKEN_URL_PATTERN = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_PLACEHOLDER_PREFIXES = (
    "REPLACE",
    "YOUR_",
    "CHANGE_ME",
    "CHANGEME",
    "PLACEHOLDER",
    "EXAMPLE_",
)


@dataclass(frozen=True)
class AnalyzerSettings:
    """Validated non-secret settings for the Telegram scalping analyzer."""

    telegram_allowed_user_ids: Tuple[int, ...]
    max_report_age_minutes: int
    signal_validity_minutes: int
    analysis_deadline_seconds: int
    market_data_timeout_seconds: int
    market_data_max_snapshot_seconds: int
    kline_limit_per_interval: int
    depth_limit_selected_symbols: int
    sl_reference_price_type: str
    leverage_reference: int
    margin_mode_reference: str
    ai_max_calls_per_analysis: int
    ai_messages_url: str
    ai_model: str
    ai_api_version: Optional[str]
    ai_auth_mode: str
    ai_max_tokens: int
    ai_timeout_seconds: int
    ai_structured_output_supported: bool
    position_margin_allocation_pct: Decimal
    target_rr: Decimal
    entry_allocation_split: Mapping[str, Decimal]
    reference_margin_total_usdt: Optional[Decimal]
    ai_effort: Optional[str] = DEFAULT_AI_EFFORT
    ai_thinking_adaptive: bool = DEFAULT_AI_THINKING_ADAPTIVE


@dataclass(frozen=True, repr=False)
class AnalyzerSecrets:
    """Validated secrets for the analyzer. Never exposes secret values in repr."""

    telegram_bot_token: str
    ai_api_key: str

    def __repr__(self) -> str:
        return (
            "AnalyzerSecrets(telegram_bot_token='[REDACTED]', "
            "ai_api_key='[REDACTED]')"
        )


@dataclass(frozen=True, repr=False)
class AnalyzerSecretRedactor:
    """Masks Telegram bot tokens and AI API keys in log/error text."""

    telegram_bot_token: str = ""
    ai_api_key: str = ""

    def __repr__(self) -> str:
        return "AnalyzerSecretRedactor(telegram_bot_token='[REDACTED]', ai_api_key='[REDACTED]')"

    def redact(self, text: str) -> str:
        if not text:
            return text
        result = text
        if self.telegram_bot_token:
            result = _TOKEN_URL_PATTERN.sub("bot[REDACTED_TOKEN]", result)
            result = result.replace(self.telegram_bot_token, "[REDACTED_TOKEN]")
        if self.ai_api_key:
            result = result.replace(self.ai_api_key, "[REDACTED_API_KEY]")
        return result


def sanitize_analyzer_exception(
    exc: BaseException, redactor: Optional[AnalyzerSecretRedactor] = None
) -> str:
    """Return a single-line redacted '<Class>: <message>' string for an exception."""
    message = " ".join(str(exc).split())
    if redactor is not None:
        message = redactor.redact(message)
    return f"{type(exc).__name__}: {message}"


def _read_json_object(path: Path, label: str) -> Dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise main.ConfigurationError(f"{label} file not found: {path}") from exc
    except OSError as exc:
        raise main.ConfigurationError(
            f"{label} file cannot be read: {path} ({exc.__class__.__name__})"
        ) from exc
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise main.ConfigurationError(
            f"{label} file is not valid JSON: {path} (line {exc.lineno})"
        ) from exc
    if not isinstance(document, dict):
        raise main.ConfigurationError(f"{label} file must contain a JSON object")
    return document


def _require_int(value: Any, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise main.ConfigurationError(f"setting '{key}' must be an integer")
    return value


def _require_positive_int(value: Any, key: str) -> int:
    number = _require_int(value, key)
    if number <= 0:
        raise main.ConfigurationError(f"setting '{key}' must be greater than zero")
    return number


def _require_bool(value: Any, key: str) -> bool:
    if not isinstance(value, bool):
        raise main.ConfigurationError(f"setting '{key}' must be a boolean")
    return value


def _require_non_empty_str(value: Any, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise main.ConfigurationError(f"setting '{key}' must be a non-empty string")
    return value.strip()


def _require_decimal_string(value: Any, key: str) -> Decimal:
    """Parse a finite Decimal strictly from a JSON string (no floats, bools, or ints)."""
    if isinstance(value, (bool, float, int)) or not isinstance(value, str):
        raise main.ConfigurationError(
            f"setting '{key}' must be a decimal string, not {type(value).__name__}"
        )
    text = value.strip()
    if not text:
        raise main.ConfigurationError(f"setting '{key}' must not be an empty string")
    try:
        parsed = Decimal(text)
    except InvalidOperation as exc:
        raise main.ConfigurationError(
            f"setting '{key}' is not a valid decimal string"
        ) from exc
    if not parsed.is_finite():
        raise main.ConfigurationError(f"setting '{key}' must be a finite decimal")
    return parsed


def _validate_allowed_user_ids(value: Any) -> Tuple[int, ...]:
    if not isinstance(value, list) or not value:
        raise main.ConfigurationError(
            "setting 'telegram_allowed_user_ids' must be a non-empty list of positive integers"
        )
    result = []
    seen = set()
    for idx, item in enumerate(value):
        uid = _require_positive_int(item, f"telegram_allowed_user_ids[{idx}]")
        if uid in seen:
            raise main.ConfigurationError(
                "setting 'telegram_allowed_user_ids' must contain unique user IDs"
            )
        seen.add(uid)
        result.append(uid)
    return tuple(result)


def _validate_ai_messages_url(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise main.ConfigurationError("setting 'ai_messages_url' must be a non-empty string")
    if value != value.strip() or any(ch.isspace() for ch in value):
        raise main.ConfigurationError(
            "setting 'ai_messages_url' must not contain whitespace"
        )
    parsed = urlparse(value)
    if not parsed.netloc or not parsed.hostname:
        raise main.ConfigurationError("setting 'ai_messages_url' must include a valid host")
    scheme = parsed.scheme.lower()
    is_loopback = parsed.hostname.lower() in {"127.0.0.1", "localhost", "::1"}
    if scheme != "https" and not (scheme == "http" and is_loopback):
        raise main.ConfigurationError(
            "setting 'ai_messages_url' must use HTTPS (HTTP allowed only for loopback)"
        )
    # Preserve the exact URL and path verbatim.
    return value


def _validate_entry_allocation_split(value: Any) -> Mapping[str, Decimal]:
    if not isinstance(value, dict):
        raise main.ConfigurationError("setting 'entry_allocation_split' must be an object")
    if set(value.keys()) != _REQUIRED_SPLIT_KEYS:
        raise main.ConfigurationError(
            "setting 'entry_allocation_split' must have exact keys 'entry_1' and 'entry_2'"
        )
    entry_1 = _require_decimal_string(value["entry_1"], "entry_allocation_split.entry_1")
    entry_2 = _require_decimal_string(value["entry_2"], "entry_allocation_split.entry_2")
    if entry_1 <= 0 or entry_2 <= 0:
        raise main.ConfigurationError(
            "setting 'entry_allocation_split' values must be greater than zero"
        )
    if entry_1 + entry_2 != Decimal("100"):
        raise main.ConfigurationError(
            "setting 'entry_allocation_split' values must sum exactly to 100"
        )
    return MappingProxyType({"entry_1": entry_1, "entry_2": entry_2})


def load_analyzer_settings(path: Path) -> AnalyzerSettings:
    """Load and validate analyzer settings from a JSON file."""
    root = _read_json_object(path, "settings")
    if "analyzer" in root:
        section = root["analyzer"]
        if not isinstance(section, dict):
            raise main.ConfigurationError("setting 'analyzer' must be a JSON object")
        doc = section
    else:
        doc = root

    if "telegram_allowed_user_ids" not in doc:
        raise main.ConfigurationError("settings file is missing 'telegram_allowed_user_ids'")
    allowed_user_ids = _validate_allowed_user_ids(doc["telegram_allowed_user_ids"])

    max_report_age_minutes = (
        _require_positive_int(doc["max_report_age_minutes"], "max_report_age_minutes")
        if "max_report_age_minutes" in doc
        else DEFAULT_MAX_REPORT_AGE_MINUTES
    )
    signal_validity_minutes = (
        _require_positive_int(doc["signal_validity_minutes"], "signal_validity_minutes")
        if "signal_validity_minutes" in doc
        else DEFAULT_SIGNAL_VALIDITY_MINUTES
    )
    analysis_deadline_seconds = (
        _require_positive_int(doc["analysis_deadline_seconds"], "analysis_deadline_seconds")
        if "analysis_deadline_seconds" in doc
        else DEFAULT_ANALYSIS_DEADLINE_SECONDS
    )
    market_data_timeout_seconds = (
        _require_positive_int(doc["market_data_timeout_seconds"], "market_data_timeout_seconds")
        if "market_data_timeout_seconds" in doc
        else DEFAULT_MARKET_DATA_TIMEOUT_SECONDS
    )
    market_data_max_snapshot_seconds = (
        _require_positive_int(
            doc["market_data_max_snapshot_seconds"], "market_data_max_snapshot_seconds"
        )
        if "market_data_max_snapshot_seconds" in doc
        else DEFAULT_MARKET_DATA_MAX_SNAPSHOT_SECONDS
    )

    kline_limit_per_interval = (
        _require_int(doc["kline_limit_per_interval"], "kline_limit_per_interval")
        if "kline_limit_per_interval" in doc
        else DEFAULT_KLINE_LIMIT_PER_INTERVAL
    )
    if not 1 <= kline_limit_per_interval <= 100:
        raise main.ConfigurationError(
            "setting 'kline_limit_per_interval' must be between 1 and 100"
        )

    depth_limit_selected_symbols = (
        _require_int(doc["depth_limit_selected_symbols"], "depth_limit_selected_symbols")
        if "depth_limit_selected_symbols" in doc
        else DEFAULT_DEPTH_LIMIT_SELECTED_SYMBOLS
    )
    if depth_limit_selected_symbols not in VALID_DEPTH_LIMITS:
        raise main.ConfigurationError(
            "setting 'depth_limit_selected_symbols' must be one of "
            f"{sorted(VALID_DEPTH_LIMITS)}"
        )

    # Locked reporting invariants
    sl_reference_price_type = (
        _require_non_empty_str(doc["sl_reference_price_type"], "sl_reference_price_type")
        if "sl_reference_price_type" in doc
        else LOCKED_SL_REFERENCE_PRICE_TYPE
    )
    if sl_reference_price_type != LOCKED_SL_REFERENCE_PRICE_TYPE:
        raise main.ConfigurationError(
            f"setting 'sl_reference_price_type' must be '{LOCKED_SL_REFERENCE_PRICE_TYPE}'"
        )

    leverage_reference = (
        _require_int(doc["leverage_reference"], "leverage_reference")
        if "leverage_reference" in doc
        else LOCKED_LEVERAGE_REFERENCE
    )
    if leverage_reference != LOCKED_LEVERAGE_REFERENCE:
        raise main.ConfigurationError(
            f"setting 'leverage_reference' must be {LOCKED_LEVERAGE_REFERENCE}"
        )

    margin_mode_reference = (
        _require_non_empty_str(doc["margin_mode_reference"], "margin_mode_reference")
        if "margin_mode_reference" in doc
        else LOCKED_MARGIN_MODE_REFERENCE
    )
    if margin_mode_reference != LOCKED_MARGIN_MODE_REFERENCE:
        raise main.ConfigurationError(
            f"setting 'margin_mode_reference' must be '{LOCKED_MARGIN_MODE_REFERENCE}'"
        )

    ai_max_calls_per_analysis = (
        _require_int(doc["ai_max_calls_per_analysis"], "ai_max_calls_per_analysis")
        if "ai_max_calls_per_analysis" in doc
        else LOCKED_AI_MAX_CALLS_PER_ANALYSIS
    )
    if ai_max_calls_per_analysis != LOCKED_AI_MAX_CALLS_PER_ANALYSIS:
        raise main.ConfigurationError(
            f"setting 'ai_max_calls_per_analysis' must be {LOCKED_AI_MAX_CALLS_PER_ANALYSIS}"
        )

    # AI settings
    if "ai_messages_url" not in doc:
        raise main.ConfigurationError("settings file is missing 'ai_messages_url'")
    ai_messages_url = _validate_ai_messages_url(doc["ai_messages_url"])

    if "ai_model" not in doc:
        raise main.ConfigurationError("settings file is missing 'ai_model'")
    ai_model = _require_non_empty_str(doc["ai_model"], "ai_model")

    if "ai_api_version" not in doc:
        ai_api_version: Optional[str] = DEFAULT_AI_API_VERSION
    else:
        raw_ver = doc["ai_api_version"]
        if raw_ver is None:
            ai_api_version = None
        elif isinstance(raw_ver, str):
            stripped_ver = raw_ver.strip()
            ai_api_version = stripped_ver if stripped_ver else None
        else:
            raise main.ConfigurationError(
                "setting 'ai_api_version' must be a string or null"
            )

    if "ai_auth_mode" not in doc:
        raise main.ConfigurationError("settings file is missing 'ai_auth_mode'")
    ai_auth_mode = _require_non_empty_str(doc["ai_auth_mode"], "ai_auth_mode")
    if ai_auth_mode not in VALID_AI_AUTH_MODES:
        raise main.ConfigurationError(
            f"setting 'ai_auth_mode' must be one of {sorted(VALID_AI_AUTH_MODES)}"
        )

    ai_max_tokens = (
        _require_positive_int(doc["ai_max_tokens"], "ai_max_tokens")
        if "ai_max_tokens" in doc
        else DEFAULT_AI_MAX_TOKENS
    )
    ai_timeout_seconds = (
        _require_positive_int(doc["ai_timeout_seconds"], "ai_timeout_seconds")
        if "ai_timeout_seconds" in doc
        else DEFAULT_AI_TIMEOUT_SECONDS
    )
    ai_structured_output_supported = (
        _require_bool(doc["ai_structured_output_supported"], "ai_structured_output_supported")
        if "ai_structured_output_supported" in doc
        else DEFAULT_AI_STRUCTURED_OUTPUT_SUPPORTED
    )
    if "ai_effort" in doc:
        raw_effort = doc["ai_effort"]
        if raw_effort is None:
            ai_effort: Optional[str] = None
        elif isinstance(raw_effort, str) and raw_effort in VALID_AI_EFFORTS:
            ai_effort = raw_effort
        else:
            raise main.ConfigurationError(
                f"setting 'ai_effort' must be null or one of {sorted(VALID_AI_EFFORTS)}"
            )
    else:
        ai_effort = DEFAULT_AI_EFFORT
    ai_thinking_adaptive = (
        _require_bool(doc["ai_thinking_adaptive"], "ai_thinking_adaptive")
        if "ai_thinking_adaptive" in doc
        else DEFAULT_AI_THINKING_ADAPTIVE
    )

    # Cross-timeout bounds
    if market_data_timeout_seconds > analysis_deadline_seconds:
        raise main.ConfigurationError(
            "setting 'market_data_timeout_seconds' must be <= 'analysis_deadline_seconds'"
        )
    if ai_timeout_seconds > analysis_deadline_seconds:
        raise main.ConfigurationError(
            "setting 'ai_timeout_seconds' must be <= 'analysis_deadline_seconds'"
        )

    # Decimal settings
    if "position_margin_allocation_pct" not in doc:
        raise main.ConfigurationError(
            "settings file is missing 'position_margin_allocation_pct'"
        )
    position_margin_allocation_pct = _require_decimal_string(
        doc["position_margin_allocation_pct"], "position_margin_allocation_pct"
    )
    if not (_MIN_ALLOCATION_PCT <= position_margin_allocation_pct <= _MAX_ALLOCATION_PCT):
        raise main.ConfigurationError(
            "setting 'position_margin_allocation_pct' must be between 1.0 and 2.0"
        )

    target_rr = (
        _require_decimal_string(doc["target_rr"], "target_rr")
        if "target_rr" in doc
        else DEFAULT_TARGET_RR
    )
    if target_rr <= 0:
        raise main.ConfigurationError("setting 'target_rr' must be greater than zero")

    entry_allocation_split = (
        _validate_entry_allocation_split(doc["entry_allocation_split"])
        if "entry_allocation_split" in doc
        else DEFAULT_ENTRY_ALLOCATION_SPLIT
    )

    if "reference_margin_total_usdt" not in doc or doc["reference_margin_total_usdt"] is None:
        reference_margin_total_usdt: Optional[Decimal] = None
    else:
        reference_margin_total_usdt = _require_decimal_string(
            doc["reference_margin_total_usdt"], "reference_margin_total_usdt"
        )
        if reference_margin_total_usdt <= 0:
            raise main.ConfigurationError(
                "setting 'reference_margin_total_usdt' must be greater than zero"
            )

    return AnalyzerSettings(
        telegram_allowed_user_ids=allowed_user_ids,
        max_report_age_minutes=max_report_age_minutes,
        signal_validity_minutes=signal_validity_minutes,
        analysis_deadline_seconds=analysis_deadline_seconds,
        market_data_timeout_seconds=market_data_timeout_seconds,
        market_data_max_snapshot_seconds=market_data_max_snapshot_seconds,
        kline_limit_per_interval=kline_limit_per_interval,
        depth_limit_selected_symbols=depth_limit_selected_symbols,
        sl_reference_price_type=sl_reference_price_type,
        leverage_reference=leverage_reference,
        margin_mode_reference=margin_mode_reference,
        ai_max_calls_per_analysis=ai_max_calls_per_analysis,
        ai_messages_url=ai_messages_url,
        ai_model=ai_model,
        ai_api_version=ai_api_version,
        ai_auth_mode=ai_auth_mode,
        ai_max_tokens=ai_max_tokens,
        ai_timeout_seconds=ai_timeout_seconds,
        ai_structured_output_supported=ai_structured_output_supported,
        ai_effort=ai_effort,
        ai_thinking_adaptive=ai_thinking_adaptive,
        position_margin_allocation_pct=position_margin_allocation_pct,
        target_rr=target_rr,
        entry_allocation_split=entry_allocation_split,
        reference_margin_total_usdt=reference_margin_total_usdt,
    )


def _is_placeholder_secret(value: str) -> bool:
    upper = value.upper()
    if any(upper.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES):
        return True
    if value.startswith("<") and value.endswith(">"):
        return True
    return False


def load_analyzer_secrets(path: Path) -> AnalyzerSecrets:
    """Load and validate telegram_bot_token and ai_api_key from secrets.json."""
    document = _read_json_object(path, "secrets")
    required = ("telegram_bot_token", "ai_api_key")
    missing = [key for key in required if key not in document]
    if missing:
        raise main.ConfigurationError(
            "secrets file is missing required keys: %s" % ", ".join(sorted(missing))
        )

    values: Dict[str, str] = {}
    for key in required:
        raw = document[key]
        if not isinstance(raw, str):
            raise main.ConfigurationError(f"secrets file key '{key}' must be a string")
        stripped = raw.strip()
        if not stripped:
            raise main.ConfigurationError(
                f"secrets file key '{key}' must not be empty or whitespace only"
            )
        if _is_placeholder_secret(stripped):
            raise main.ConfigurationError(
                f"secrets file key '{key}' still holds a placeholder value; replace it "
                "with the real value"
            )
        values[key] = stripped

    return AnalyzerSecrets(
        telegram_bot_token=values["telegram_bot_token"],
        ai_api_key=values["ai_api_key"],
    )


def load_default_analyzer_settings() -> AnalyzerSettings:
    """Load analyzer settings from the project's settings.json."""
    return load_analyzer_settings(main.SETTINGS_FILE)


def load_default_analyzer_secrets() -> AnalyzerSecrets:
    """Load analyzer secrets from the project's secrets.json."""
    return load_analyzer_secrets(main.SECRETS_FILE)

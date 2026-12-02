"""Binance Futures Market Monitor.

Read-only market monitor for Binance USDⓈ-M USDT-margined perpetual contracts.
Every monitoring round uses three Binance REST requests (server time,
exchange information, and the all-symbol 24h ticker), ranks the five strongest
and five weakest 24h percentage movers, and publishes one plain-text Telegram
report per fully successful hourly UTC round.

No Binance account API key, no trading, and no market data storage are used.
"""

import contextlib
import json
import logging
import logging.handlers
import os
import re
import signal
import statistics
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import requests

# ---------------------------------------------------------------------------
# Fixed program values. These are code constants, not settings.
# ---------------------------------------------------------------------------

TOP_N = 5
BOTTOM_N = 5
MIN_RANKED_PAIRS = 10
TELEGRAM_MAX_CHARS = 4096
CLOCK_SKEW_TOLERANCE_MS = 1000
STARTUP_SYNC_RETRY_SECONDS = 60

# Telegram commands and buttons. Only /analyze is offered: the rest of the old
# dead menu (/start /status /analyze with no behaviour behind them) is replaced
# by this single manual trigger so nothing is left dangling.
TELEGRAM_COMMAND_ANALYZE = "/analyze"
TELEGRAM_COMMAND_HELP = "/help"
TELEGRAM_BUTTON_ANALYZE_NOW = "⚡ Analisis sekarang"
TELEGRAM_MENU_COMMANDS = (
    (TELEGRAM_COMMAND_ANALYZE, "Jalankan analisis laporan sekarang (bukan jadwal)"),
    (TELEGRAM_COMMAND_HELP, "Lihat panduan singkat bot"),
)
TELEGRAM_HELP_TEXT = (
    "Bot laporan pasar Binance futures.\n"
    "Ketik /analyze lalu klik tombol untuk membuat laporan dan analisis sekarang,\n"
    "di luar jadwal jam UTC. Laporan utama selalu dikirim terlebih dahulu."
)

MINIMUM_PYTHON_VERSION = (3, 10)

# Exit codes live in this single place.
EXIT_CODE_SUCCESS = 0
EXIT_CODE_RUNTIME_FAILURE = 1
EXIT_CODE_INVALID_CONFIGURATION = 2
EXIT_CODE_BINANCE_418_HALT = 78

# ---------------------------------------------------------------------------
# Paths. Every path is resolved against the directory that holds this file so
# the program behaves identically on Windows and Ubuntu regardless of the
# current working directory.
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent

SETTINGS_FILE = BASE_DIR / "settings.json"
SECRETS_FILE = BASE_DIR / "secrets.json"
STATE_FILE = BASE_DIR / "state.json"
LOG_DIRECTORY = BASE_DIR / "logs"
INSTANCE_LOCK_FILE = BASE_DIR / ".instance.lock"


def project_path(*parts: str) -> Path:
    """Return a path inside the project directory, independent of the cwd."""
    return BASE_DIR.joinpath(*parts)


class ConfigurationError(Exception):
    """Raised when a configuration file is missing, malformed, or invalid."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

REQUIRED_SETTING_KEYS: Tuple[str, ...] = (
    "check_interval_minutes",
    "time_reference",
    "min_quote_volume_usdt",
    "request_timeout_seconds",
    "max_retries",
    "retry_delays_seconds",
    "max_data_age_minutes",
    "log_retention_files",
    "excluded_assets",
)


@dataclass(frozen=True)
class Settings:
    """Validated program settings loaded from settings.json."""

    check_interval_minutes: int
    time_reference: str
    min_quote_volume_usdt: Decimal
    request_timeout_seconds: int
    max_retries: int
    retry_delays_seconds: Tuple[int, ...]
    max_data_age_minutes: int
    log_retention_files: int
    excluded_assets: Tuple[str, ...]


def _require_integer(value: Any, key: str) -> int:
    """Return value as an int. A bool is never accepted as an integer."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigurationError("setting '%s' must be an integer" % key)
    return value


def _require_positive_integer(value: Any, key: str) -> int:
    number = _require_integer(value, key)
    if number <= 0:
        raise ConfigurationError("setting '%s' must be greater than zero" % key)
    return number


def _require_decimal(value: Any, key: str) -> Decimal:
    """Parse a positive finite Decimal. A float is never accepted."""
    if isinstance(value, bool):
        raise ConfigurationError("setting '%s' must be a number" % key)
    if isinstance(value, float):
        raise ConfigurationError(
            "setting '%s' must be written as an integer or a decimal string, "
            "not as a floating point number" % key
        )
    if isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, str):
        try:
            number = Decimal(value)
        except InvalidOperation:
            raise ConfigurationError("setting '%s' must be a number" % key)
    else:
        raise ConfigurationError("setting '%s' must be a number" % key)
    if not number.is_finite():
        raise ConfigurationError("setting '%s' must be a finite number" % key)
    if number <= 0:
        raise ConfigurationError("setting '%s' must be greater than zero" % key)
    return number


def validate_excluded_assets(value: Any) -> Tuple[str, ...]:
    """Validate the owner-reviewed list of base assets to exclude.

    The list must be non-empty, hold unique uppercase asset codes, and carry no
    blank entries. The application validates the shape only; the human review of
    the list itself is the owner's responsibility.
    """
    if not isinstance(value, list) or not value:
        raise ConfigurationError(
            "setting 'excluded_assets' must be a non-empty list of uppercase asset "
            "codes; the program refuses to run until the owner populates it"
        )
    codes: List[str] = []
    for entry in value:
        if not isinstance(entry, str) or not entry.strip():
            raise ConfigurationError(
                "setting 'excluded_assets' must contain non-empty asset codes"
            )
        if entry != entry.strip():
            raise ConfigurationError(
                "setting 'excluded_assets' must not contain asset codes with "
                "surrounding whitespace"
            )
        if entry != entry.upper():
            raise ConfigurationError(
                "setting 'excluded_assets' must contain uppercase asset codes"
            )
        if entry in codes:
            raise ConfigurationError(
                "setting 'excluded_assets' must contain unique asset codes"
            )
        codes.append(entry)
    return tuple(codes)


def load_settings(path: Path) -> Settings:
    """Load and validate settings.json. Raises ConfigurationError on any problem."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigurationError("settings file not found: %s" % path)
    except OSError as exc:
        raise ConfigurationError(
            "settings file cannot be read: %s (%s)" % (path, exc.__class__.__name__)
        )
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigurationError(
            "settings file is not valid JSON: %s (line %d)" % (path, exc.lineno)
        )
    if not isinstance(document, dict):
        raise ConfigurationError("settings file must contain a JSON object")

    missing = [key for key in REQUIRED_SETTING_KEYS if key not in document]
    if missing:
        raise ConfigurationError(
            "settings file is missing required keys: %s" % ", ".join(sorted(missing))
        )

    check_interval_minutes = _require_integer(
        document["check_interval_minutes"], "check_interval_minutes"
    )
    if check_interval_minutes not in (30, 60):
        raise ConfigurationError(
            "setting 'check_interval_minutes' must be 30 or 60 (checks at minute 0 and 30)"
        )

    time_reference = document["time_reference"]
    if not isinstance(time_reference, str) or time_reference != "utc":
        raise ConfigurationError("setting 'time_reference' must be 'utc'")

    min_quote_volume_usdt = _require_decimal(
        document["min_quote_volume_usdt"], "min_quote_volume_usdt"
    )

    request_timeout_seconds = _require_positive_integer(
        document["request_timeout_seconds"], "request_timeout_seconds"
    )

    max_retries = _require_integer(document["max_retries"], "max_retries")
    if not 0 <= max_retries <= 3:
        raise ConfigurationError("setting 'max_retries' must be an integer from 0 to 3")

    retry_delays_value = document["retry_delays_seconds"]
    if not isinstance(retry_delays_value, list):
        raise ConfigurationError("setting 'retry_delays_seconds' must be a list")
    retry_delays: List[int] = []
    for index, delay in enumerate(retry_delays_value):
        delay_value = _require_integer(delay, "retry_delays_seconds[%d]" % index)
        if delay_value <= 0:
            raise ConfigurationError(
                "setting 'retry_delays_seconds[%d]' must be greater than zero" % index
            )
        retry_delays.append(delay_value)
    if len(retry_delays) < max_retries:
        raise ConfigurationError(
            "setting 'retry_delays_seconds' must hold at least %d entries, one per "
            "allowed retry" % max_retries
        )

    max_data_age_minutes = _require_positive_integer(
        document["max_data_age_minutes"], "max_data_age_minutes"
    )

    log_retention_files = _require_integer(
        document["log_retention_files"], "log_retention_files"
    )
    if not 1 <= log_retention_files <= 7:
        raise ConfigurationError("setting 'log_retention_files' must be an integer from 1 to 7")

    excluded_assets = validate_excluded_assets(document["excluded_assets"])

    return Settings(
        check_interval_minutes=check_interval_minutes,
        time_reference=time_reference,
        min_quote_volume_usdt=min_quote_volume_usdt,
        request_timeout_seconds=request_timeout_seconds,
        max_retries=max_retries,
        retry_delays_seconds=tuple(retry_delays),
        max_data_age_minutes=max_data_age_minutes,
        log_retention_files=log_retention_files,
        excluded_assets=excluded_assets,
    )


def load_default_settings() -> Settings:
    """Load settings.json from the project directory."""
    return load_settings(SETTINGS_FILE)


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------

REQUIRED_SECRET_KEYS: Tuple[str, ...] = ("telegram_bot_token", "telegram_chat_id")

_PLACEHOLDER_PREFIX = "REPLACE"


@dataclass(frozen=True)
class Secrets:
    """Telegram credentials loaded from the runtime secrets file."""

    telegram_bot_token: str
    telegram_chat_id: str
    ai_api_key: Optional[str] = None


def _read_json_document(path: Path, label: str) -> Any:
    """Read a JSON document. Errors never expose the file content."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigurationError("%s file not found: %s" % (label, path))
    except OSError as exc:
        raise ConfigurationError(
            "%s file cannot be read: %s (%s)" % (label, path, exc.__class__.__name__)
        )
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigurationError(
            "%s file is not valid JSON: %s (line %d)" % (label, path, exc.lineno)
        )


def _reject_placeholder(key: str) -> None:
    """Refuse an unchanged example placeholder. The value is never printed."""
    raise ConfigurationError(
        "secrets file key '%s' still holds the example placeholder; replace it "
        "with the real value" % key
    )


def load_secrets(path: Path) -> Secrets:
    """Load and validate the runtime secrets file.

    A missing file, malformed JSON, a missing key, a non-string value, a
    whitespace-only value, or an unchanged placeholder is rejected. Error
    messages name the offending key but never print any secret value.
    """
    document = _read_json_document(path, "secrets")
    if not isinstance(document, dict):
        raise ConfigurationError("secrets file must contain a JSON object")

    missing = [key for key in REQUIRED_SECRET_KEYS if key not in document]
    if missing:
        raise ConfigurationError(
            "secrets file is missing required keys: %s" % ", ".join(sorted(missing))
        )

    values: Dict[str, str] = {}
    for key in REQUIRED_SECRET_KEYS:
        value = document[key]
        if not isinstance(value, str):
            raise ConfigurationError("secrets file key '%s' must be a string" % key)
        if not value.strip():
            raise ConfigurationError(
                "secrets file key '%s' must not be empty or whitespace only" % key
            )
        if value.strip().upper().startswith(_PLACEHOLDER_PREFIX):
            _reject_placeholder(key)
        values[key] = value.strip()

    ai_api_key: Optional[str] = None
    if "ai_api_key" in document:
        raw_ai = document["ai_api_key"]
        if not isinstance(raw_ai, str):
            raise ConfigurationError(
                "secrets file key 'ai_api_key' must be a string"
            )
        if not raw_ai.strip():
            raise ConfigurationError(
                "secrets file key 'ai_api_key' must not be empty or whitespace only"
            )
        if raw_ai.strip().upper().startswith(_PLACEHOLDER_PREFIX):
            _reject_placeholder("ai_api_key")
        ai_api_key = raw_ai.strip()

    return Secrets(
        telegram_bot_token=values["telegram_bot_token"],
        telegram_chat_id=values["telegram_chat_id"],
        ai_api_key=ai_api_key,
    )


def load_default_secrets() -> Secrets:
    """Load secrets.json from the project directory."""
    return load_secrets(SECRETS_FILE)


# ---------------------------------------------------------------------------
# Runtime state
# ---------------------------------------------------------------------------

STATE_KEYS: Tuple[str, ...] = (
    "binance_418_halt",
    "next_fetch_not_before_utc",
    "blocked_at_utc",
    "blocked_until_utc",
    "manual_recovery_note",
)

TIMESTAMP_STATE_KEYS: Tuple[str, ...] = (
    "next_fetch_not_before_utc",
    "blocked_at_utc",
    "blocked_until_utc",
)


@dataclass(frozen=True)
class RuntimeState:
    """Control state that must survive a restart. It holds no market data."""

    binance_418_halt: bool = False
    next_fetch_not_before_utc: Optional[datetime] = None
    blocked_at_utc: Optional[datetime] = None
    blocked_until_utc: Optional[datetime] = None
    manual_recovery_note: str = ""


def parse_utc_timestamp(value: Any, key: str) -> Optional[datetime]:
    """Parse a timezone-aware UTC ISO-8601 timestamp, or None for null."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(
            "state file key '%s' must be null or a timezone-aware UTC ISO-8601 "
            "timestamp" % key
        )
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ConfigurationError(
            "state file key '%s' is not a valid ISO-8601 timestamp" % key
        )
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ConfigurationError(
            "state file key '%s' must carry a UTC offset" % key
        )
    return parsed.astimezone(timezone.utc)


def format_utc_timestamp(value: Optional[datetime]) -> Optional[str]:
    """Render a timestamp as a timezone-aware UTC ISO-8601 string."""
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ConfigurationError(
            "state timestamp must be timezone-aware UTC; a naive local timestamp "
            "is never accepted"
        )
    return value.astimezone(timezone.utc).isoformat()


def load_state(path: Path) -> RuntimeState:
    """Load and validate the runtime state file.

    A missing, unreadable, malformed, or structurally invalid state file is a
    fail-closed startup error. The program never recreates the state silently.
    """
    document = _read_json_document(path, "state")
    if not isinstance(document, dict):
        raise ConfigurationError("state file must contain a JSON object")

    missing = [key for key in STATE_KEYS if key not in document]
    if missing:
        raise ConfigurationError(
            "state file is missing required keys: %s" % ", ".join(sorted(missing))
        )
    unknown = [key for key in document if key not in STATE_KEYS]
    if unknown:
        raise ConfigurationError(
            "state file holds unexpected keys: %s" % ", ".join(sorted(unknown))
        )

    halt = document["binance_418_halt"]
    if not isinstance(halt, bool):
        raise ConfigurationError("state file key 'binance_418_halt' must be a boolean")

    note = document["manual_recovery_note"]
    if not isinstance(note, str):
        raise ConfigurationError(
            "state file key 'manual_recovery_note' must be a string"
        )

    timestamps = {
        key: parse_utc_timestamp(document[key], key) for key in TIMESTAMP_STATE_KEYS
    }
    return RuntimeState(
        binance_418_halt=halt,
        next_fetch_not_before_utc=timestamps["next_fetch_not_before_utc"],
        blocked_at_utc=timestamps["blocked_at_utc"],
        blocked_until_utc=timestamps["blocked_until_utc"],
        manual_recovery_note=note,
    )


def load_default_state() -> RuntimeState:
    """Load state.json from the project directory."""
    return load_state(STATE_FILE)


def state_to_document(state: RuntimeState) -> Dict[str, Any]:
    """Render the runtime state as the JSON document that is stored on disk."""
    return {
        "binance_418_halt": state.binance_418_halt,
        "next_fetch_not_before_utc": format_utc_timestamp(
            state.next_fetch_not_before_utc
        ),
        "blocked_at_utc": format_utc_timestamp(state.blocked_at_utc),
        "blocked_until_utc": format_utc_timestamp(state.blocked_until_utc),
        "manual_recovery_note": state.manual_recovery_note,
    }


def write_state(path: Path, state: RuntimeState) -> None:
    """Validate and store the runtime state atomically.

    The document is written to a temporary file in the same directory, flushed
    and fsynced, then moved over the target with os.replace. An interrupted
    write never leaves partial JSON behind, and an invalid state never
    overwrites the previous valid file.

    Atomic replacement needs write permission on the project directory itself,
    not only on the state file, because the temporary file is created there.
    """
    document = state_to_document(state)
    for key in TIMESTAMP_STATE_KEYS:
        parse_utc_timestamp(document[key], key)
    directory = path.parent
    handle = None
    temporary_path: Optional[Path] = None
    try:
        file_descriptor, temporary_name = tempfile.mkstemp(
            dir=str(directory), prefix=path.name + ".", suffix=".tmp"
        )
        temporary_path = Path(temporary_name)
        handle = os.fdopen(file_descriptor, "w", encoding="utf-8")
        json.dump(document, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        handle = None
        os.replace(str(temporary_path), str(path))
        temporary_path = None
    finally:
        if handle is not None:
            handle.close()
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


@dataclass
class RuntimeStateStore:
    """Owns the runtime state and stores every change atomically.

    The state is the only control data that has to survive a restart, so the
    store is the single place that changes it. A change is written to disk
    first and kept in memory afterwards, so the file and the running program
    never disagree.
    """

    path: Path
    state: RuntimeState

    def replace(self, **changes: Any) -> RuntimeState:
        """Apply the changes, store the result atomically, and keep it."""
        updated = replace(self.state, **changes)
        write_state(self.path, updated)
        self.state = updated
        return updated


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOGGER_NAME = "binance_market_monitor"
LOG_FILE_NAME = "market-monitor.log"
LOG_FORMAT = "%(asctime)s UTC | %(levelname)s | %(name)s | %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# A Telegram request address always carries the bot token as bot<digits>:<token>.
_TOKEN_URL_PATTERN = re.compile(r"bot\d+:[A-Za-z0-9_\-]+")

# The HTTP libraries may log request addresses at DEBUG level. They are never
# allowed to emit records below WARNING.
_HTTP_LIBRARY_LOGGERS = ("urllib3", "requests", "requests.packages.urllib3")


@dataclass(frozen=True)
class SecretRedactor:
    """Masks the Telegram credentials in every text that reaches a handler."""

    telegram_bot_token: str
    telegram_chat_id: str

    def redact(self, text: str) -> str:
        """Return the text with the token and the chat id masked."""
        if not text:
            return text
        token = self.telegram_bot_token
        if token:
            text = _TOKEN_URL_PATTERN.sub("bot[REDACTED_TOKEN]", text)
            text = text.replace(token, "[REDACTED_TOKEN]")
        chat_id = self.telegram_chat_id
        if chat_id:
            if len(chat_id) > 4:
                text = text.replace(chat_id, "***" + chat_id[-4:])
            else:
                text = text.replace(chat_id, "[REDACTED_CHAT_ID]")
        return text


class SecretRedactionFilter(logging.Filter):
    """Masks the Telegram credentials in every record that reaches a handler."""

    def __init__(self, redactor: SecretRedactor) -> None:
        super().__init__()
        self.redactor = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - a broken format string
            message = str(record.msg)
        record.msg = self.redactor.redact(message)
        record.args = ()
        if record.exc_info:
            record.exc_text = self.redactor.redact(
                logging.Formatter().formatException(record.exc_info)
            )
        elif record.exc_text:
            record.exc_text = self.redactor.redact(record.exc_text)
        return True


class HttpLibraryDebugFilter(logging.Filter):
    """Drops debug records of the HTTP client libraries.

    The HTTP libraries can print the request address at debug level, and the
    Telegram request address carries the bot token. These records are refused
    even when a logger level is changed by other code.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno <= logging.DEBUG and _is_http_library_logger(record.name):
            return False
        return True


class UtcLogFormatter(logging.Formatter):
    """Renders every line with an explicit UTC timestamp and masked secrets."""

    def __init__(self, redactor: SecretRedactor) -> None:
        super().__init__(fmt=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
        self.converter = time.gmtime
        self.redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self.redactor.redact(super().format(record))


def _is_http_library_logger(logger_name: str) -> bool:
    """Report whether the logger belongs to the HTTP client libraries."""
    return any(
        logger_name == name or logger_name.startswith(name + ".")
        for name in _HTTP_LIBRARY_LOGGERS
    )


# The active redactor is used by sanitize_exception() so that an error is safe
# to log even when the caller holds no reference to the logging setup.
_ACTIVE_REDACTOR: Optional[SecretRedactor] = None


def sanitize_exception(
    exception: BaseException, redactor: Optional[SecretRedactor] = None
) -> str:
    """Return a safe description of an exception: its class and a masked message.

    Exception messages from the HTTP client can contain the request address,
    which carries the Telegram bot token, so the message is masked before it
    is written to a log.
    """
    message = " ".join(str(exception).split())
    active = redactor if redactor is not None else _ACTIVE_REDACTOR
    if active is not None:
        message = active.redact(message)
    return "%s: %s" % (type(exception).__name__, message)


@dataclass(frozen=True)
class LoggingSetup:
    """The handlers and the redactor that the rest of the program uses."""

    redactor: SecretRedactor
    logger: logging.Logger
    file_handler: logging.handlers.TimedRotatingFileHandler
    events: "MonitorLogger"


class MonitorLogger:
    """Writes the program events in one fixed vocabulary.

    Every method renders a plain text line that carries only operational
    facts. Request bodies, response bodies, and full request addresses are
    never accepted here, so they cannot reach a log file.
    """

    def __init__(self, logger: logging.Logger, redactor: SecretRedactor) -> None:
        self._logger = logger
        self.redactor = redactor

    def _write(self, level: int, event: str, detail: str = "") -> None:
        message = event if not detail else "%s | %s" % (event, detail)
        self._logger.log(level, self.redactor.redact(message))

    def check_started(self, mode: str, reference_time_utc: Optional[str] = None) -> None:
        """Record the start of a monitoring round."""
        detail = "mode=%s" % mode
        if reference_time_utc:
            detail += " reference=%s" % reference_time_utc
        self._write(logging.INFO, "check started", detail)

    def check_finished(self, outcome: str, elapsed_seconds: float) -> None:
        """Record the end of a monitoring round."""
        self._write(
            logging.INFO,
            "check finished",
            "outcome=%s elapsed=%.3fs" % (outcome, elapsed_seconds),
        )

    def eligible_pair_count(self, count: int) -> None:
        """Record how many contracts passed the eligibility filter."""
        self._write(logging.INFO, "eligible pairs", "count=%d" % count)

    def filtered_pair_count(self, count: int, excluded: int = 0) -> None:
        """Record how many contracts remained after the numeric filters."""
        self._write(
            logging.INFO,
            "filtered pairs",
            "count=%d excluded=%d" % (count, excluded),
        )

    def snapshot_freshness(self, freshness: "SnapshotFreshness") -> None:
        """Record the age of the market summary of the candidates.

        The smallest, the largest, and the median age are recorded for every
        round, so the real behaviour of the close time of the exchange can be
        reviewed during the live smoke test.
        """
        self._write(
            logging.INFO,
            "snapshot freshness",
            "min_age_ms=%d max_age_ms=%d median_age_ms=%.0f"
            % (
                freshness.minimum_age_ms,
                freshness.maximum_age_ms,
                freshness.median_age_ms,
            ),
        )

    def ranked_results(self, group: str, entries: Sequence[Dict[str, str]]) -> None:
        """Record the ranked contracts of one group.

        The group names the relative position inside the filtered 24 hour
        snapshot of the round, for example ``strongest`` or ``weakest``. Every
        entry carries the symbol and the change, price, and volume. Raw
        request or response text is never accepted.
        """
        for position, entry in enumerate(entries, start=1):
            self._write(
                logging.INFO,
                "ranked result",
                "group=%s position=%d symbol=%s change=%s price=%s volume=%s"
                % (
                    group,
                    position,
                    entry.get("symbol", ""),
                    entry.get("change", ""),
                    entry.get("price", ""),
                    entry.get("volume", ""),
                ),
            )

    def send_outcome(self, outcome: str, detail: str = "") -> None:
        """Record the outcome of a Telegram delivery attempt."""
        self._write(logging.INFO, "telegram outcome", "result=%s %s" % (outcome, detail))

    def report_built(self, length: int, reference_time_utc: str) -> None:
        """Record that the report of the round was built.

        The ten ranked contracts are recorded by ``ranked_results``, so only
        the size of the message and its reference time are written here.
        """
        self._write(
            logging.INFO,
            "report built",
            "length=%d reference=%s" % (length, reference_time_utc),
        )

    def cancellation(self, reason: str, detail: str = "") -> None:
        """Record why a round was cancelled."""
        self._write(logging.WARNING, "round cancelled", "reason=%s %s" % (reason, detail))

    def binance_request(
        self,
        endpoint: str,
        status: str,
        duration_ms: float,
        usage_header: Optional[str] = None,
        usage_value: Optional[str] = None,
    ) -> None:
        """Record the timing, the status, and the weight usage of a request."""
        detail = "endpoint=%s status=%s duration=%.0fms" % (endpoint, status, duration_ms)
        if usage_header and usage_value:
            detail += " usage_header=%s usage_value=%s" % (usage_header, usage_value)
        self._write(logging.INFO, "binance request", detail)

    def error(self, context: str, exception: BaseException) -> None:
        """Record a failure with a safe description of the exception."""
        self._write(
            logging.ERROR,
            "error",
            "context=%s reason=%s" % (context, sanitize_exception(exception, self.redactor)),
        )

    def info(self, event: str, detail: str = "") -> None:
        """Record an operational note that has no dedicated event."""
        self._write(logging.INFO, event, detail)


def configure_logging(
    settings: Settings,
    secrets: Secrets,
    log_directory: Optional[Path] = None,
    console: bool = True,
) -> LoggingSetup:
    """Install the program handlers and return the logging setup.

    The log folder is created when it is missing. The active log file rotates
    at midnight UTC and keeps at most log_retention_files - 1 archives, so the
    folder never holds more than log_retention_files files. Every handler
    carries the redaction filter, and the HTTP client loggers are held at
    WARNING so that no request address is ever logged at DEBUG level.
    """
    global _ACTIVE_REDACTOR

    directory = LOG_DIRECTORY if log_directory is None else Path(log_directory)
    directory.mkdir(parents=True, exist_ok=True)

    redactor = SecretRedactor(
        telegram_bot_token=secrets.telegram_bot_token,
        telegram_chat_id=secrets.telegram_chat_id,
    )
    _ACTIVE_REDACTOR = redactor

    formatter = UtcLogFormatter(redactor)
    redaction_filter = SecretRedactionFilter(redactor)
    debug_filter = HttpLibraryDebugFilter()

    file_handler = logging.handlers.TimedRotatingFileHandler(
        filename=str(directory / LOG_FILE_NAME),
        when="midnight",
        utc=True,
        backupCount=settings.log_retention_files - 1,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.addFilter(redaction_filter)
    file_handler.addFilter(debug_filter)
    handlers: List[logging.Handler] = [file_handler]

    if console:
        console_handler = logging.StreamHandler(sys.stderr)
        console_handler.setFormatter(formatter)
        console_handler.addFilter(redaction_filter)
        console_handler.addFilter(debug_filter)
        handlers.append(console_handler)

    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        if getattr(handler, "binance_monitor_handler", False):
            root_logger.removeHandler(handler)
            handler.close()
    for handler in handlers:
        handler.binance_monitor_handler = True  # type: ignore[attr-defined]
        root_logger.addHandler(handler)
    root_logger.setLevel(logging.INFO)

    for name in _HTTP_LIBRARY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = True

    return LoggingSetup(
        redactor=redactor,
        logger=logger,
        file_handler=file_handler,
        events=MonitorLogger(logger, redactor),
    )


# ---------------------------------------------------------------------------
# Binance HTTP client
# ---------------------------------------------------------------------------

BINANCE_BASE_URL = "https://fapi.binance.com"

# The load usage header always names the interval, for example
# X-MBX-USED-WEIGHT-1M. A header named only X-MBX-USED-WEIGHT is never
# expected by Binance, so it is never read.
_USAGE_HEADER_PATTERN = re.compile(r"^X-MBX-USED-WEIGHT-\d+[A-Za-z]$", re.IGNORECASE)

_RETRY_AFTER_HEADER = "Retry-After"

# The number of times a single request waits for an active restriction. The
# wait is recomputed from the monotonic counter after every sleep, so one
# sleep is normally enough. The bound only protects against a clock that
# never advances.
_MAX_WAIT_SLEEP_ROUNDS = 4


class BinanceError(Exception):
    """Base class of the failures reported by the Binance client."""


class BinanceRequestError(BinanceError):
    """A Binance request failed. The round is cancelled without a retry."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(("%s %s" % (reason, detail)).strip())
        self.reason = reason
        self.detail = detail


class BinanceRateLimited(BinanceError):
    """Binance answered HTTP 429. The round is cancelled and a wait is stored."""

    def __init__(self, reason: str, retry_after: Optional[int] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


class BinanceHalt(BinanceError):
    """Binance answered HTTP 418. The program stops with the halt exit code."""


@dataclass(frozen=True)
class BinanceResponse:
    """The result of one successful Binance request."""

    endpoint: str
    status_code: int
    payload: Any
    usage_header: Optional[str]
    usage_value: Optional[str]
    received_monotonic: float


def _usage_header(headers: Any) -> Tuple[Optional[str], Optional[str]]:
    """Return the name and value of the load usage header, when present.

    The header that Binance actually sent is returned, so the recorded name is
    the real one. A missing header never invalidates otherwise valid data.
    """
    try:
        items = list(headers.items())
    except AttributeError:
        return None, None
    for name, value in items:
        if _USAGE_HEADER_PATTERN.match(str(name)):
            return str(name), str(value)
    return None, None


def _parse_retry_after(value: Any) -> Optional[int]:
    """Return the number of seconds in a valid Retry-After header.

    A missing, malformed, or negative value yields None, so the program
    invents no delay of its own.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text or not text.isascii() or not text.isdigit():
        return None
    return int(text)


class BinanceClient:
    """The one controlled way to call Binance.

    Every request goes through :meth:`get`. The request carries the configured
    timeout as the single requests timeout, which bounds the wait for the
    connection and for the answer; it is not a guarantee for the total wall
    clock time of the whole exchange. A request is never repeated and never
    refetched automatically.

    Two control states are handled here because only the client sees the
    response headers:

    * HTTP 429 stops the round. A valid ``Retry-After`` is stored as
      ``next_fetch_not_before_utc`` in the runtime state, so the wait survives
      a restart. An absent or invalid header stores nothing.
    * HTTP 418 stores the local halt marker and stops the program.

    The stored deadlines are computed from the synchronized UTC clock of the
    host. The report timestamps and the hourly schedule use the official
    Binance server time instead.
    """

    def __init__(
        self,
        settings: Settings,
        store: RuntimeStateStore,
        events: MonitorLogger,
        session: Any = None,
        monotonic: Optional[Callable[[], float]] = None,
        utc_now: Optional[Callable[[], datetime]] = None,
        sleep: Optional[Callable[[float], None]] = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._events = events
        self._session = requests.Session() if session is None else session
        self._monotonic = time.monotonic if monotonic is None else monotonic
        self._utc_now = (
            (lambda: datetime.now(timezone.utc)) if utc_now is None else utc_now
        )
        self._sleep = time.sleep if sleep is None else sleep
        # The monotonic deadline of a wait that is already known, so the stored
        # UTC deadline is evaluated only once per process.
        self._deadline_monotonic: Optional[float] = None
        # The failure that cancelled the current round, so no further request
        # of that round is sent.
        self._round_error: Optional[BinanceError] = None

    # -- round control ----------------------------------------------------

    def begin_round(self) -> None:
        """Clear the cancellation of the previous round."""
        self._round_error = None

    @property
    def monotonic(self) -> Callable[[], float]:
        """The monotonic counter. It never moves backwards."""
        return self._monotonic

    @property
    def sleep(self) -> Callable[[float], None]:
        """The wait function. It is injectable, so the tests never really wait."""
        return self._sleep

    def _remaining_wait_seconds(self) -> float:
        """Return the seconds that still have to be waited before a request."""
        if self._deadline_monotonic is not None:
            return max(0.0, self._deadline_monotonic - self._monotonic())
        deadline = self._store.state.next_fetch_not_before_utc
        if deadline is None:
            return 0.0
        remaining = (deadline - self._utc_now()).total_seconds()
        if remaining <= 0:
            return 0.0
        # The stored UTC deadline is evaluated once, against the synchronized
        # host clock. Every later check uses the monotonic counter.
        self._deadline_monotonic = self._monotonic() + remaining
        return remaining

    def _clear_wait(self) -> None:
        """Drop the stored wait once it has elapsed."""
        self._deadline_monotonic = None
        if self._store.state.next_fetch_not_before_utc is not None:
            self._store.replace(next_fetch_not_before_utc=None)

    def _await_clearance(self) -> None:
        """Wait out an active restriction before a request is sent.

        The remaining wait is taken from the monotonic counter, so a change of
        the wall clock of the host cannot shorten or extend it.
        """
        for _ in range(_MAX_WAIT_SLEEP_ROUNDS):
            remaining = self._remaining_wait_seconds()
            if remaining <= 0:
                self._clear_wait()
                return
            self._events.info(
                "binance wait active", "remaining_seconds=%.1f" % remaining
            )
            self._sleep(remaining)
        raise BinanceRequestError("binance_wait_not_elapsed")

    # -- requests ---------------------------------------------------------

    def get(
        self, endpoint: str, params: Optional[Dict[str, Any]] = None
    ) -> BinanceResponse:
        """Perform one Binance GET request and return its result.

        Raises BinanceRateLimited on HTTP 429, BinanceHalt on HTTP 418, and
        BinanceRequestError for every other failure. A failure cancels the
        round: no further request of that round is sent and no request is
        repeated.
        """
        if self._round_error is not None:
            raise self._round_error

        self._await_clearance()

        url = BINANCE_BASE_URL + endpoint
        started = self._monotonic()
        try:
            response = self._session.get(
                url,
                params=params,
                timeout=self._settings.request_timeout_seconds,
            )
        except requests.exceptions.Timeout as exc:
            self._events.binance_request(endpoint, "timeout", self._elapsed_ms(started))
            self._events.error("binance request %s" % endpoint, exc)
            raise self._cancel(
                BinanceRequestError(
                    "binance_timeout", sanitize_exception(exc, self._events.redactor)
                )
            ) from exc
        except requests.exceptions.ConnectionError as exc:
            self._events.binance_request(
                endpoint, "connection_error", self._elapsed_ms(started)
            )
            self._events.error("binance request %s" % endpoint, exc)
            raise self._cancel(
                BinanceRequestError(
                    "binance_connection_error",
                    sanitize_exception(exc, self._events.redactor),
                )
            ) from exc
        except requests.exceptions.RequestException as exc:
            self._events.binance_request(endpoint, "error", self._elapsed_ms(started))
            self._events.error("binance request %s" % endpoint, exc)
            raise self._cancel(
                BinanceRequestError(
                    "binance_request_failed",
                    sanitize_exception(exc, self._events.redactor),
                )
            ) from exc

        # The moment the answer arrived. It anchors the estimate of the
        # Binance time, so it is read before the body is decoded.
        received_monotonic = self._monotonic()
        duration_ms = (received_monotonic - started) * 1000.0
        status = response.status_code
        usage_header, usage_value = _usage_header(response.headers)
        self._events.binance_request(
            endpoint, str(status), duration_ms, usage_header, usage_value
        )

        if status == 429:
            raise self._handle_rate_limit(endpoint, response)
        if status == 418:
            raise self._handle_halt(endpoint, response)
        if not 200 <= status < 300:
            error = BinanceRequestError("binance_http_status_%d" % status)
            self._events.cancellation(error.reason, "endpoint=%s" % endpoint)
            raise self._cancel(error)

        return BinanceResponse(
            endpoint=endpoint,
            status_code=status,
            payload=self._decode(endpoint, response),
            usage_header=usage_header,
            usage_value=usage_value,
            received_monotonic=received_monotonic,
        )

    def _cancel(self, error: BinanceError) -> BinanceError:
        """Remember the failure that cancels the round and return it."""
        self._round_error = error
        return error

    def cancel_round(self, error: BinanceError) -> BinanceError:
        """Cancel the round with a failure the client did not raise itself.

        The round pipeline uses it when a successful answer turns out to hold
        unusable data, for example a server time that is not a timestamp.
        """
        return self._cancel(error)

    def _elapsed_ms(self, started: float) -> float:
        return (self._monotonic() - started) * 1000.0

    def _decode(self, endpoint: str, response: Any) -> Any:
        """Decode the answer body. A body that is not JSON fails the request."""
        try:
            return response.json()
        except ValueError as exc:
            self._events.error("binance response %s" % endpoint, exc)
            raise self._cancel(
                BinanceRequestError("binance_unreadable_response")
            ) from exc

    # -- control states ---------------------------------------------------

    def _handle_rate_limit(self, endpoint: str, response: Any) -> BinanceRateLimited:
        """Stop the round after HTTP 429 and store the wait when it is valid.

        A valid Retry-After becomes the stored not-before moment. An absent
        or invalid header stores nothing, so no delay is invented.
        """
        retry_after = _parse_retry_after(response.headers.get(_RETRY_AFTER_HEADER))
        if retry_after is not None:
            deadline = self._utc_now() + timedelta(seconds=retry_after)
            self._store.replace(next_fetch_not_before_utc=deadline)
            self._deadline_monotonic = self._monotonic() + retry_after
        error = BinanceRateLimited("binance_rate_limited", retry_after)
        self._events.cancellation(
            "binance_rate_limited",
            "endpoint=%s retry_after=%s" % (endpoint, retry_after),
        )
        return self._cancel(error)

    def _handle_halt(self, endpoint: str, response: Any) -> BinanceHalt:
        """Store the local halt marker after HTTP 418 and stop the program.

        The marker stays active after the expected end of the block. Only the
        owner clears it, after reviewing the cause.
        """
        retry_after = _parse_retry_after(response.headers.get(_RETRY_AFTER_HEADER))
        received_at = self._utc_now()
        changes: Dict[str, Any] = {
            "binance_418_halt": True,
            "blocked_at_utc": received_at,
        }
        if retry_after is not None:
            changes["blocked_until_utc"] = received_at + timedelta(seconds=retry_after)
        self._store.replace(**changes)
        error = BinanceHalt("binance_418_halt")
        self._events.cancellation(
            "binance_418_halt",
            "endpoint=%s blocked_until_utc=%s"
            % (endpoint, format_utc_timestamp(changes.get("blocked_until_utc"))),
        )
        return self._cancel(error)


# ---------------------------------------------------------------------------
# Server time and UTC scheduling arithmetic
# ---------------------------------------------------------------------------

SERVER_TIME_ENDPOINT = "/fapi/v1/time"

# The number of times the wait for a boundary is re-evaluated. Each round
# re-reads the official server time, so a wait that ends early is corrected
# instead of being trusted blindly.
_MAX_BOUNDARY_WAIT_ROUNDS = 4


class ServerTimeError(BinanceError):
    """The official server time could not be used.

    The round is cancelled. The program never falls back to the wall clock of
    the computer.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(("%s %s" % (reason, detail)).strip())
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class BinanceTime:
    """The official Binance time of one round and the estimate derived from it.

    ``server_time_ms`` is the value the exchange reported. The estimate adds
    the monotonic time that passed since the answer was received, so it moves
    forward without ever consulting the wall clock of the computer.
    """

    server_time_ms: int
    received_monotonic: float

    def estimate_ms(self, monotonic_now: float) -> int:
        """Return the estimated Binance time in milliseconds."""
        elapsed_ms = int((monotonic_now - self.received_monotonic) * 1000)
        return self.server_time_ms + elapsed_ms

    def reference_datetime(self) -> datetime:
        """Return the report reference time: the server time cut to the minute."""
        return datetime.fromtimestamp(
            (self.server_time_ms // 60000) * 60, tz=timezone.utc
        )


def parse_server_time(payload: Any) -> int:
    """Return the server time in milliseconds from a time answer.

    Only a positive integer is accepted. A boolean, a float, a string, zero,
    a negative number, and a missing value are all invalid. The function never
    falls back to the wall clock of the computer.
    """
    if not isinstance(payload, dict):
        raise ServerTimeError("server_time_invalid_payload")
    if "serverTime" not in payload:
        raise ServerTimeError("server_time_missing")
    value = payload["serverTime"]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ServerTimeError("server_time_invalid_value")
    if value <= 0:
        raise ServerTimeError("server_time_invalid_value")
    return value


def fetch_server_time(client: BinanceClient) -> BinanceTime:
    """Fetch and validate the official Binance time of the current round.

    A failure cancels the round before any other market data is fetched.
    """
    response = client.get(SERVER_TIME_ENDPOINT)
    try:
        server_time_ms = parse_server_time(response.payload)
    except ServerTimeError as error:
        client.cancel_round(error)
        raise
    return BinanceTime(
        server_time_ms=server_time_ms, received_monotonic=response.received_monotonic
    )


def next_interval_boundary(estimate_ms: int, interval_minutes: int = 30) -> int:
    """Return the first boundary of the given interval strictly after the estimate.

    A moment that lies exactly on a boundary belongs to the interval that just
    ended, so the next boundary is the following one. With a 30-minute interval
    the boundaries fall at minute 0 and minute 30 of every hour.
    """
    interval_ms = interval_minutes * 60 * 1000
    return (estimate_ms // interval_ms + 1) * interval_ms


def boundary_datetime(boundary_ms: int) -> datetime:
    """Return an hour boundary as a timezone-aware UTC moment."""
    return datetime.fromtimestamp(boundary_ms / 1000.0, tz=timezone.utc)


class BinanceTimeScheduler:
    """Reads the official Binance time and keeps the hourly schedule.

    The schedule is built on the estimate of the Binance time, which is the
    server time of the round plus the monotonic time that passed since the
    answer arrived. The wall clock of the computer is never read, so a change
    of the time zone or of the clock cannot move a report or shorten a wait.
    """

    def __init__(self, client: BinanceClient, events: "MonitorLogger") -> None:
        self._client = client
        self._events = events

    def estimate_ms(self, current: BinanceTime) -> int:
        """Return the current estimate of the Binance time in milliseconds."""
        return current.estimate_ms(self._client.monotonic())

    def next_boundary_ms(self, current: BinanceTime) -> int:
        """Return the first hour boundary strictly after the current estimate."""
        return next_interval_boundary(self.estimate_ms(current), 30)

    def synchronize(self) -> BinanceTime:
        """Read the official time at startup and compute the first boundary.

        This read is outside the three counted requests of a round. When it
        fails, the failure is logged and the read is repeated every
        STARTUP_SYNC_RETRY_SECONDS until it succeeds, so a reboot before the
        network is ready does not leave the program idle.

        A rate limit is handled by the client: the wait is stored and is
        honoured before the next request, so the read is only repeated after
        that deadline and never before it. A local halt is not retried: it
        ends the program.
        """
        while True:
            self._client.begin_round()
            try:
                return fetch_server_time(self._client)
            except BinanceHalt:
                raise
            except BinanceRateLimited as error:
                # The client waits out the stored deadline before the next
                # request, so no delay of its own is invented here.
                self._events.cancellation(
                    "binance_rate_limited",
                    "context=startup time synchronization retry_after=%s"
                    % error.retry_after,
                )
                if error.retry_after is not None:
                    continue
            except BinanceError as error:
                self._events.error("startup time synchronization", error)
            self._events.info(
                "startup time synchronization retry",
                "delay_seconds=%d" % STARTUP_SYNC_RETRY_SECONDS,
            )
            self._client.sleep(float(STARTUP_SYNC_RETRY_SECONDS))

    def wait_for_boundary(self, boundary_ms: int, current: BinanceTime) -> BinanceTime:
        """Wait for the boundary and return the fresh server time of that moment.

        The official server time is read again after the wait. When the fresh
        time is still earlier than the boundary, the remainder is waited out
        and the time is read again, so a round never starts before its
        boundary. A late wake runs exactly one round; missed boundaries are
        skipped and never replayed.
        """
        for _ in range(_MAX_BOUNDARY_WAIT_ROUNDS):
            remaining_ms = boundary_ms - self.estimate_ms(current)
            if remaining_ms > 0:
                self._events.info(
                    "waiting for the hour boundary",
                    "target=%s remaining_seconds=%.1f"
                    % (
                        boundary_datetime(boundary_ms).strftime("%Y-%m-%d %H:%M UTC"),
                        remaining_ms / 1000.0,
                    ),
                )
                self._client.sleep(remaining_ms / 1000.0)
            current = fetch_server_time(self._client)
            if self.estimate_ms(current) >= boundary_ms:
                return current
        raise ServerTimeError("hour_boundary_not_reached")


# ---------------------------------------------------------------------------
# Contract catalogue
# ---------------------------------------------------------------------------

EXCHANGE_INFO_ENDPOINT = "/fapi/v1/exchangeInfo"

# The monitored contract profile. The filter is strict on purpose: a contract
# of any other type, including TRADIFI_PERPETUAL, is not monitored.
_MONITORED_CONTRACT_TYPE = "PERPETUAL"
_MONITORED_STATUS = "TRADING"
_MONITORED_QUOTE_ASSET = "USDT"
_MONITORED_MARGIN_ASSET = "USDT"

# The fields every symbol entry of the answer has to carry, so the eligibility
# can be decided.
_REQUIRED_SYMBOL_FIELDS = (
    "symbol",
    "contractType",
    "status",
    "baseAsset",
    "quoteAsset",
    "marginAsset",
)

# The filter that carries the display precision of the price. The price
# precision field of the answer is never used as a substitute for it.
_PRICE_FILTER_TYPE = "PRICE_FILTER"


class ContractListError(BinanceError):
    """The contract catalogue could not be used.

    The round is cancelled. No contract is ever added or removed from a
    hard-coded list: the eligibility is recalculated from every answer.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(("%s %s" % (reason, detail)).strip())
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class EligibleContract:
    """One monitored contract of the current round.

    The symbol is the identity that joins the contract with the market data
    of the same round. The tick size carries the display precision of the
    price.
    """

    symbol: str
    base_asset: str
    tick_size: Decimal


def _parse_tick_size(value: Any, symbol: str) -> Decimal:
    """Return a tick size as a finite positive Decimal.

    Only an integer or a decimal string is accepted. A boolean, a floating
    point number, a missing value, a malformed value, zero, a negative
    number, and a non-finite value are all rejected.
    """
    if isinstance(value, bool) or isinstance(value, float):
        raise ContractListError("exchange_info_invalid_tick_size", "symbol=%s" % symbol)
    if isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, str):
        try:
            number = Decimal(value)
        except InvalidOperation:
            raise ContractListError(
                "exchange_info_invalid_tick_size", "symbol=%s" % symbol
            )
    else:
        raise ContractListError("exchange_info_invalid_tick_size", "symbol=%s" % symbol)
    if not number.is_finite() or number <= 0:
        raise ContractListError("exchange_info_invalid_tick_size", "symbol=%s" % symbol)
    return number


def _price_filter_tick_size(filters: Any, symbol: str) -> Decimal:
    """Return the tick size of the single PRICE_FILTER of a contract."""
    if not isinstance(filters, list):
        raise ContractListError("exchange_info_invalid_filters", "symbol=%s" % symbol)
    price_filters: List[Dict[str, Any]] = []
    for entry in filters:
        if not isinstance(entry, dict):
            raise ContractListError("exchange_info_invalid_filters", "symbol=%s" % symbol)
        if entry.get("filterType") == _PRICE_FILTER_TYPE:
            price_filters.append(entry)
    if len(price_filters) != 1:
        raise ContractListError(
            "exchange_info_price_filter_count",
            "symbol=%s count=%d" % (symbol, len(price_filters)),
        )
    return _parse_tick_size(price_filters[0].get("tickSize"), symbol)


def parse_exchange_info(
    payload: Any, excluded_assets: Sequence[str]
) -> Tuple[EligibleContract, ...]:
    """Return the monitored contracts of the current catalogue answer.

    A contract is monitored when it is a perpetual contract, is trading, is
    quoted and margined in USDT, and its base asset is not covered by the
    exclusion list of the owner. The symbol is the identity of the contract
    and has to be unique in the answer.

    An answer that is empty, malformed, or incomplete cancels the round.
    """
    if not isinstance(payload, dict):
        raise ContractListError("exchange_info_invalid_payload")
    symbols = payload.get("symbols")
    if not isinstance(symbols, list):
        raise ContractListError("exchange_info_missing_symbols")
    if not symbols:
        raise ContractListError("exchange_info_empty_symbols")

    excluded = {code.strip().upper() for code in excluded_assets}
    identities = set()
    contracts: List[EligibleContract] = []

    for entry in symbols:
        if not isinstance(entry, dict):
            raise ContractListError("exchange_info_invalid_symbol_entry")
        missing = [field for field in _REQUIRED_SYMBOL_FIELDS if field not in entry]
        if missing:
            raise ContractListError(
                "exchange_info_incomplete_symbol_entry",
                "missing=%s" % ",".join(sorted(missing)),
            )
        text_fields = (
            "symbol",
            "contractType",
            "status",
            "baseAsset",
            "quoteAsset",
            "marginAsset",
        )
        for field in text_fields:
            if not isinstance(entry[field], str):
                raise ContractListError(
                    "exchange_info_incomplete_symbol_entry", "field=%s" % field
                )

        symbol = entry["symbol"]
        if not symbol.strip():
            raise ContractListError("exchange_info_empty_symbol_identity")
        if symbol != symbol.strip():
            raise ContractListError(
                "exchange_info_invalid_symbol_identity", "symbol=%s" % symbol
            )
        if symbol in identities:
            raise ContractListError(
                "exchange_info_duplicate_symbol_identity", "symbol=%s" % symbol
            )
        identities.add(symbol)

        if entry["contractType"] != _MONITORED_CONTRACT_TYPE:
            continue
        if entry["status"] != _MONITORED_STATUS:
            continue
        if entry["quoteAsset"] != _MONITORED_QUOTE_ASSET:
            continue
        if entry["marginAsset"] != _MONITORED_MARGIN_ASSET:
            continue

        base_asset = entry["baseAsset"].strip()
        if base_asset.upper() in excluded:
            continue

        contracts.append(
            EligibleContract(
                symbol=symbol,
                base_asset=base_asset,
                tick_size=_price_filter_tick_size(entry.get("filters"), symbol),
            )
        )
    return tuple(contracts)


def fetch_eligible_contracts(
    client: BinanceClient, excluded_assets: Sequence[str]
) -> Tuple[EligibleContract, ...]:
    """Fetch the contract catalogue and return the monitored contracts.

    An unusable answer cancels the round, so no later request of that round
    is sent.
    """
    response = client.get(EXCHANGE_INFO_ENDPOINT)
    try:
        return parse_exchange_info(response.payload, excluded_assets)
    except ContractListError as error:
        client.cancel_round(error)
        raise


# ---------------------------------------------------------------------------
# Market summary
# ---------------------------------------------------------------------------

TICKER_24H_ENDPOINT = "/fapi/v1/ticker/24hr"

# The documented request weight of every request of a normal round. The total
# of 42 weight units is a reviewed reference and has to be revalidated against
# the official documentation when Binance changes its limits.
REQUEST_WEIGHTS: Dict[str, int] = {
    SERVER_TIME_ENDPOINT: 1,
    EXCHANGE_INFO_ENDPOINT: 1,
    TICKER_24H_ENDPOINT: 40,
}

ROUND_REQUEST_WEIGHT = sum(REQUEST_WEIGHTS.values())


class MarketDataError(BinanceError):
    """The market summary could not be used.

    The round is cancelled. No partial market is ever ranked: a missing or
    repeated symbol removes the whole answer, not a single contract.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(("%s %s" % (reason, detail)).strip())
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class MarketSnapshot:
    """The market summary of one eligible contract of the current round.

    The values are kept exactly as the exchange sent them, because the
    numeric rules belong to the validity step that follows. A value that
    turns out to be unusable removes its own contract from the ranking and
    never the whole round.
    """

    symbol: str
    tick_size: Decimal
    last_price: Any
    price_change_percent: Any
    quote_volume: Any
    open_time: Any
    close_time: Any


@dataclass(frozen=True)
class MarketSnapshotResult:
    """The market summary of a round and the moment its answer arrived.

    The moment anchors the estimate of the Binance time that the freshness
    check compares the close time of the summary with.
    """

    snapshots: Tuple[MarketSnapshot, ...]
    received_monotonic: float


def parse_market_snapshot(
    payload: Any, contracts: Sequence[EligibleContract]
) -> Tuple[MarketSnapshot, ...]:
    """Return the market summary of every eligible contract of the round.

    The answer has to be the list of ticker objects that Binance answers with
    when no symbol is requested. Every eligible contract of the same round
    needs exactly one record. A repeated symbol, a missing expected symbol,
    and an answer that is not a list of objects cancel the round.
    """
    if not isinstance(payload, list):
        raise MarketDataError("ticker_invalid_payload")
    if not payload:
        raise MarketDataError("ticker_empty_payload")

    records: Dict[str, Dict[str, Any]] = {}
    for entry in payload:
        if not isinstance(entry, dict):
            raise MarketDataError("ticker_invalid_entry")
        symbol = entry.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            raise MarketDataError("ticker_invalid_symbol_identity")
        if symbol != symbol.strip():
            raise MarketDataError("ticker_invalid_symbol_identity")
        if symbol in records:
            raise MarketDataError(
                "ticker_duplicate_symbol_identity", "symbol=%s" % symbol
            )
        records[symbol] = entry

    snapshots: List[MarketSnapshot] = []
    for contract in contracts:
        entry = records.get(contract.symbol)
        if entry is None:
            raise MarketDataError("ticker_missing_symbol", "symbol=%s" % contract.symbol)
        snapshots.append(
            MarketSnapshot(
                symbol=contract.symbol,
                tick_size=contract.tick_size,
                last_price=entry.get("lastPrice"),
                price_change_percent=entry.get("priceChangePercent"),
                quote_volume=entry.get("quoteVolume"),
                open_time=entry.get("openTime"),
                close_time=entry.get("closeTime"),
            )
        )
    return tuple(snapshots)


def fetch_market_snapshot(
    client: BinanceClient, contracts: Sequence[EligibleContract]
) -> MarketSnapshotResult:
    """Fetch the full 24 hour summary and join it with the catalogue.

    One request without a symbol parameter returns the summary of the whole
    market, so no contract is fetched on its own. An unusable answer cancels
    the round, so no later request of that round is sent.

    The moment the answer arrived is carried along, because the freshness
    check compares the summary with the estimate of the Binance time taken
    at that very moment.
    """
    response = client.get(TICKER_24H_ENDPOINT)
    try:
        snapshots = parse_market_snapshot(response.payload, contracts)
    except MarketDataError as error:
        client.cancel_round(error)
        raise
    return MarketSnapshotResult(
        snapshots=snapshots, received_monotonic=response.received_monotonic
    )


# ---------------------------------------------------------------------------
# Ranking candidates
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RankingCandidate:
    """One contract of the current round that passed the numeric filters.

    The values are decimals, so the comparison with the volume threshold and
    the ordering of the ranking are exact. Nothing is rounded here: the
    rounding belongs to the report.
    """

    symbol: str
    tick_size: Decimal
    last_price: Decimal
    price_change_percent: Decimal
    quote_volume: Decimal


def _parse_decimal_value(value: Any) -> Optional[Decimal]:
    """Return value as a finite Decimal, or None when it is unusable.

    A boolean, a floating point number, a missing value, an empty text, a
    malformed text, and a non-finite value such as NaN or Infinity all return
    None, so the caller can remove that contract from the ranking.
    """
    if isinstance(value, bool) or isinstance(value, float):
        return None
    if isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = Decimal(text)
        except InvalidOperation:
            return None
    else:
        return None
    if not number.is_finite():
        return None
    return number


def _candidate_of(snapshot: MarketSnapshot) -> Optional[RankingCandidate]:
    """Return the candidate of one market record, or None when it is unusable.

    A traded value that is zero or negative, and a last price that is zero or
    negative, remove only their own contract from the ranking. The round
    itself stays consistent, so an unusable value never cancels it.
    """
    volume = _parse_decimal_value(snapshot.quote_volume)
    if volume is None or volume <= 0:
        return None
    price = _parse_decimal_value(snapshot.last_price)
    if price is None or price <= 0:
        return None
    change = _parse_decimal_value(snapshot.price_change_percent)
    if change is None:
        return None
    return RankingCandidate(
        symbol=snapshot.symbol,
        tick_size=snapshot.tick_size,
        last_price=price,
        price_change_percent=change,
        quote_volume=volume,
    )


def select_ranking_candidates(
    snapshots: Sequence[MarketSnapshot], min_quote_volume: Decimal
) -> Tuple[RankingCandidate, ...]:
    """Return the contracts of the round that can reach the ranking.

    A contract becomes a candidate when its traded value is readable, positive,
    and at least the configured minimum. A contract whose own numbers are
    unusable is removed from the ranking; it never cancels the round.
    """
    candidates: List[RankingCandidate] = []
    for snapshot in snapshots:
        candidate = _candidate_of(snapshot)
        if candidate is None:
            continue
        if candidate.quote_volume < min_quote_volume:
            continue
        candidates.append(candidate)
    return tuple(candidates)


# ---------------------------------------------------------------------------
# Snapshot freshness
# ---------------------------------------------------------------------------


class FreshnessError(BinanceError):
    """The market summary of the candidates does not satisfy the freshness bound.

    The round is cancelled. An unusable timestamp cannot be checked safely,
    and a summary that is too old or too far in the future must never reach
    the report.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(("%s %s" % (reason, detail)).strip())
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class SnapshotFreshness:
    """The observed age of the candidates of one round, in milliseconds.

    The values are recorded for every round so the real behaviour of the
    close time of the exchange can be reviewed during the live smoke test.
    """

    minimum_age_ms: int
    maximum_age_ms: int
    median_age_ms: float


def _parse_market_timestamp(value: Any) -> Optional[int]:
    """Return value as a millisecond timestamp, or None when it is unusable.

    Only a non-negative whole number is accepted. A boolean, a float, a text,
    and a missing value are all invalid, because the age of a summary cannot
    be computed from them.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


def check_snapshot_freshness(
    snapshots: Sequence[MarketSnapshot],
    candidates: Sequence[RankingCandidate],
    estimate_ms: int,
    max_age_minutes: int,
) -> SnapshotFreshness:
    """Check the age of the market summary of the ranking candidates.

    The age of a candidate is the estimated Binance time of the round minus
    the close time of its market record. The estimate is the server time of
    the round plus the monotonic time that passed until the market summary
    answer arrived, so the wall clock of the computer is never read.

    An unusable timestamp on a candidate, an age beyond the configured bound,
    and an age beyond the future tolerance all cancel the round. A contract
    that is not a candidate is never checked, so a quiet contract with an old
    close time never cancels a check.
    """
    bound_ms = max_age_minutes * 60 * 1000
    records = {snapshot.symbol: snapshot for snapshot in snapshots}
    ages: List[int] = []

    for candidate in candidates:
        snapshot = records.get(candidate.symbol)
        if snapshot is None:
            raise FreshnessError(
                "snapshot_missing_record", "symbol=%s" % candidate.symbol
            )
        open_time = _parse_market_timestamp(snapshot.open_time)
        close_time = _parse_market_timestamp(snapshot.close_time)
        if open_time is None or close_time is None:
            raise FreshnessError(
                "snapshot_invalid_timestamp", "symbol=%s" % candidate.symbol
            )
        if open_time > close_time:
            raise FreshnessError(
                "snapshot_invalid_timestamp", "symbol=%s" % candidate.symbol
            )
        age_ms = estimate_ms - close_time
        if age_ms > bound_ms:
            raise FreshnessError(
                "snapshot_data_too_old",
                "symbol=%s age_ms=%d bound_ms=%d" % (candidate.symbol, age_ms, bound_ms),
            )
        if age_ms < -CLOCK_SKEW_TOLERANCE_MS:
            raise FreshnessError(
                "snapshot_data_in_future",
                "symbol=%s age_ms=%d" % (candidate.symbol, age_ms),
            )
        ages.append(age_ms)

    if not ages:
        return SnapshotFreshness(
            minimum_age_ms=0, maximum_age_ms=0, median_age_ms=0.0
        )
    return SnapshotFreshness(
        minimum_age_ms=min(ages),
        maximum_age_ms=max(ages),
        median_age_ms=float(statistics.median(ages)),
    )


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


class RankingError(BinanceError):
    """The candidates of the round cannot form a ranking.

    The round is cancelled. A report built from fewer distinct contracts than
    the documented minimum would describe the market only partially.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(("%s %s" % (reason, detail)).strip())
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class MarketRanking:
    """The strongest and the weakest contracts of one round.

    Both groups are relative positions inside the filtered 24 hour snapshot of
    the round. They are never a prediction of the next price movement.
    """

    strongest: Tuple[RankingCandidate, ...]
    weakest: Tuple[RankingCandidate, ...]


def _change_descending(candidate: RankingCandidate) -> Tuple[Decimal, str, str]:
    """Order key of the strongest group: the highest change comes first."""
    return (
        -candidate.price_change_percent,
        candidate.symbol.upper(),
        candidate.symbol,
    )


def _change_ascending(candidate: RankingCandidate) -> Tuple[Decimal, str, str]:
    """Order key of the weakest group: the lowest change comes first."""
    return (
        candidate.price_change_percent,
        candidate.symbol.upper(),
        candidate.symbol,
    )


def rank_candidates(candidates: Sequence[RankingCandidate]) -> MarketRanking:
    """Select the five strongest and the five weakest contracts of the round.

    The raw percentage change orders the candidates, so every value stays
    exact and the rounding belongs to the report. Equal changes are ordered by
    the uppercase symbol, so the same round always produces the same ranking
    whatever order the candidates arrive in.

    The weakest group is taken from the contracts that are not in the
    strongest group, so a contract never appears twice in the report. Fewer
    distinct contracts than the documented minimum cancel the round.
    """
    unique: Dict[str, RankingCandidate] = {}
    for candidate in candidates:
        unique.setdefault(candidate.symbol, candidate)
    if len(unique) < MIN_RANKED_PAIRS:
        raise RankingError(
            "insufficient_ranked_pairs",
            "count=%d required=%d" % (len(unique), MIN_RANKED_PAIRS),
        )
    ordered = sorted(unique.values(), key=_change_descending)
    strongest = tuple(ordered[:TOP_N])
    weakest = tuple(sorted(ordered[-BOTTOM_N:], key=_change_ascending))
    return MarketRanking(strongest=strongest, weakest=weakest)


def _ranked_entry(candidate: RankingCandidate) -> Dict[str, str]:
    """Render one ranked contract for the log.

    The values are the raw decimals of the round. The rounding and the
    display scale belong to the report.
    """
    return {
        "symbol": candidate.symbol,
        "change": str(candidate.price_change_percent),
        "price": str(candidate.last_price),
        "volume": str(candidate.quote_volume),
    }


# ---------------------------------------------------------------------------
# Telegram report
# ---------------------------------------------------------------------------

# The month names of the report header. The mapping is fixed, so the report
# never depends on the locale of the operating system.
INDONESIAN_MONTH_NAMES = (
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
)

REPORT_TITLE = "📊 LAPORAN PASAR FUTURES BINANCE"
REPORT_STRONGEST_HEADING = "🚀 %d TERKUAT" % TOP_N
REPORT_WEAKEST_HEADING = "📉 %d TERLEMAH" % BOTTOM_N
REPORT_NOTE = (
    "ℹ️ Catatan: Peringkat menggambarkan perubahan harga 24 jam, bukan prediksi "
    "arah harga berikutnya."
)
# The marker shown on every ranked contract line. The up/down glyph is chosen
# by the sign of the change, so a reader sees the direction at a glance while
# the value still carries its explicit numeric sign.
REPORT_LINE_MARKER_UP = "▲"
REPORT_LINE_MARKER_DOWN = "▼"

# The display scale of a price is the number of decimals of the normalized
# tick size. A price is never rounded to more places than the exchange allows.
PERCENT_DISPLAY_SCALE = 1
VOLUME_DISPLAY_SCALE = 2


class ReportError(BinanceError):
    """The report of the round cannot be built.

    A report that breaks the length limit of Telegram is never truncated and
    never split, so the round is cancelled and nothing is sent.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(("%s %s" % (reason, detail)).strip())
        self.reason = reason
        self.detail = detail


def format_report_timestamp(moment: datetime) -> str:
    """Render a reference time as ``DD NamaBulan YYYY | HH:MM UTC``.

    The month name comes from the fixed Indonesian mapping, so the report is
    identical on every machine regardless of the locale of the operating
    system. The moment is expected to be timezone-aware UTC.
    """
    if moment.tzinfo is None or moment.utcoffset() != timedelta(0):
        raise ReportError(
            "report_reference_invalid",
            "the report reference time must be timezone-aware UTC",
        )
    utc = moment.astimezone(timezone.utc)
    month = INDONESIAN_MONTH_NAMES[utc.month - 1]
    return "%02d %s %04d | %02d:%02d UTC" % (
        utc.day,
        month,
        utc.year,
        utc.hour,
        utc.minute,
    )


def price_display_scale(tick_size: Decimal) -> int:
    """Return the number of decimals a price is shown with.

    The scale is ``max(0, -exponent)`` of the normalized tick size, so a tick
    size of 0.00100000 gives three decimals and a tick size of 10.00000000,
    which normalizes to 1E+1, gives no decimals at all.
    """
    normalized = tick_size.normalize()
    exponent = normalized.as_tuple().exponent
    if not isinstance(exponent, int):
        # A NaN or an infinity carries a string exponent. Such a tick size is
        # rejected by the contract catalogue, so it never reaches the report.
        return 0
    return max(0, -exponent)


def _quantize(value: Decimal, quantum: Decimal) -> Decimal:
    """Round a value to a quantum without overflowing the decimal context.

    The default context holds 28 significant digits, so a value with more
    digits than that cannot be quantized. The precision is raised for this
    single operation, so an unusual value from the exchange cannot break the
    report of the round.
    """
    digits = len(value.as_tuple().digits)
    with localcontext() as context:
        context.prec = max(
            context.prec, digits + abs(quantum.as_tuple().exponent) + 2
        )
        return value.quantize(quantum, rounding=ROUND_HALF_UP)


def format_price(value: Decimal, tick_size: Decimal) -> str:
    """Render a last price with the decimal scale of the tick size."""
    scale = price_display_scale(tick_size)
    rounded = _quantize(value, Decimal(1).scaleb(-scale))
    return format(rounded, "f")


def format_percentage(value: Decimal) -> str:
    """Render a percentage change with one decimal and an explicit sign.

    A change that rounds to zero is shown as ``0.0%`` without a sign, so a
    value of -0.04 never appears as ``-0.0%``.
    """
    rounded = _quantize(value, Decimal(1).scaleb(-PERCENT_DISPLAY_SCALE))
    if rounded == 0:
        return format(abs(rounded), "f") + "%"
    return format(rounded, "+f") + "%"


def format_quote_volume(value: Decimal) -> str:
    """Render a traded value with two decimals and a thousands separator.

    The comma separates the thousands and the period separates the decimals,
    independently of the locale of the operating system.
    """
    rounded = _quantize(value, Decimal(1).scaleb(-VOLUME_DISPLAY_SCALE))
    return format(rounded, ",.2f")


def format_report_line(position: int, candidate: RankingCandidate) -> str:
    """Render one ranked contract as a line of the report."""
    marker = (
        REPORT_LINE_MARKER_UP
        if candidate.price_change_percent >= 0
        else REPORT_LINE_MARKER_DOWN
    )
    return "%s %d. %s | %s | Harga: %s USDT | Volume 24J: %s USDT" % (
        marker,
        position,
        candidate.symbol,
        format_percentage(candidate.price_change_percent),
        format_price(candidate.last_price, candidate.tick_size),
        format_quote_volume(candidate.quote_volume),
    )


def build_report(
    ranking: MarketRanking, reference_time: datetime
) -> str:
    """Build the plain-text report of one fully successful round.

    The layout follows the fixed template of the program: the title, the
    reference time of the round, the strongest group, the weakest group, and
    the note that states the ranking is not a prediction. The message is
    plain text without any markup, so Telegram needs no parse mode.

    A message that would exceed the length limit of Telegram is never
    truncated and never split. The build fails instead, so the round is
    cancelled and nothing is sent.
    """
    header = format_report_timestamp(reference_time)
    lines: List[str] = [REPORT_TITLE, header, ""]
    lines.append(REPORT_STRONGEST_HEADING)
    for position, candidate in enumerate(ranking.strongest, start=1):
        lines.append(format_report_line(position, candidate))
    lines.append("")
    lines.append(REPORT_WEAKEST_HEADING)
    for position, candidate in enumerate(ranking.weakest, start=1):
        lines.append(format_report_line(position, candidate))
    lines.append("")
    lines.append(REPORT_NOTE)
    message = "\n".join(lines)
    if len(message) > TELEGRAM_MAX_CHARS:
        raise ReportError(
            "report_too_long",
            "length=%d limit=%d" % (len(message), TELEGRAM_MAX_CHARS),
        )
    return message


# ---------------------------------------------------------------------------
# Single-instance lock
# ---------------------------------------------------------------------------

# The number of bytes that are locked on Windows. The first byte of the lock
# file carries the lock; the owner information is written beside it.
LOCK_BYTE_COUNT = 1


# Telegram delivery
# ---------------------------------------------------------------------------

# The address of the Telegram delivery endpoint. The bot token is appended
# at the call site and is never part of this constant, so it can never be
# printed or copied out of the secrets.
TELEGRAM_BASE_URL = "https://api.telegram.org"


# The outcomes of a delivery attempt. A send that was only started is never
# recorded as delivered; delivery is recorded only when Telegram confirms it
# in its JSON answer.
DELIVERY_DELIVERED = "DELIVERED"
DELIVERY_REJECTED_RETRYABLE = "REJECTED_RETRYABLE"
DELIVERY_REJECTED_PERMANENT = "REJECTED_PERMANENT"
DELIVERY_NOT_SENT = "NOT_SENT"
DELIVERY_UNCONFIRMED = "UNCONFIRMED"

# The outcome recorded when a retry would no longer fit inside the hour the
# report belongs to. No stale report is ever sent into the next hour.
DELIVERY_FAILED = "FAILED"


def _telegram_retry_after(payload: Any) -> Optional[int]:
    """Return the seconds in a valid Telegram ``retry_after``.

    Telegram sends the value of ``parameters.retry_after`` as a number. Only a
    positive integer or a positive integer string is accepted; anything else
    keeps the stored delay empty so the program invents no wait of its own.
    A bool is never a delay here for the same reason as every other numeric
    field of this program.
    """
    if not isinstance(payload, dict):
        return None
    parameters = payload.get("parameters")
    value = None if not isinstance(parameters, dict) else parameters.get("retry_after")
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        seconds = value
    elif isinstance(value, str):
        text = value.strip()
        if not text or not text.isascii() or not text.isdigit():
            return None
        seconds = int(text)
    else:
        return None
    return seconds if seconds > 0 else None


def _telegram_rejection_reason(payload: Any) -> str:
    """Return a stable reason for a confirmed client rejection of the send.

    The reason is derived only from the ``description`` of the Telegram
    answer, reduced to a known set of lowercase words, so it never carries
    the request address or any raw answer text into the log.
    """
    text = ""
    if isinstance(payload, dict):
        description = payload.get("description")
        if isinstance(description, str):
            text = " ".join(description.lower().split())
    if "chat" in text and ("not found" in text or "chat id" in text):
        return "chat_not_found"
    if "blocked" in text or "chat blocked" in text:
        return "bot_blocked"
    if "token" in text or "unauthorized" in text or "auth" in text:
        return "unauthorized"
    return "bad_request"


def classify_telegram_answer(response: Any) -> Tuple[str, Optional[int]]:
    """Classify one Telegram answer that could be read completely.

    A delivered send needs an HTTP success whose JSON body carries
    ``ok=True`` and a returned ``result`` object. A confirmed HTTP 429 with
    ``ok=False`` is a temporary rejection whose optional ``retry_after`` is
    returned. Every other confirmed client rejection is permanent and is
    never retried. A body that is not usable JSON yields an unconfirmed
    result so it can never be recorded as delivered.
    """
    status = getattr(response, "status_code", None)
    if not isinstance(status, int):
        return DELIVERY_UNCONFIRMED, "answer_invalid"
    try:
        payload = response.json()
    except (ValueError, AttributeError, TypeError):
        return DELIVERY_UNCONFIRMED, "answer_not_json"
    if not isinstance(payload, dict):
        return DELIVERY_UNCONFIRMED, "answer_invalid"
    ok = payload.get("ok")
    if isinstance(ok, bool) and ok and status in (200, 201, 202, 203, 204):
        result = payload.get("result")
        if isinstance(result, dict):
            return DELIVERY_DELIVERED, None
        return DELIVERY_UNCONFIRMED, "success_without_result"
    if status == 429:
        return DELIVERY_REJECTED_RETRYABLE, _telegram_retry_after(payload)
    if isinstance(status, int) and 400 <= status < 500:
        return DELIVERY_REJECTED_PERMANENT, _telegram_rejection_reason(payload)
    if isinstance(status, int) and 500 <= status < 600:
        return DELIVERY_UNCONFIRMED, "server_error"
    return DELIVERY_UNCONFIRMED, "answer_invalid"


def _send_once(
    text: str,
    settings: Settings,
    secrets: Secrets,
    events: "MonitorLogger",
    session: Any = None,
) -> Tuple[str, Optional[int]]:
    """Send one report to Telegram and return its outcome and retry_after.

    The send uses only the chat id and the message text, and it bounds the
    wait with the configured request timeout. The attempt is never recorded
    as delivered by starting it. The returned outcome is one of the
    ``DELIVERY_*`` constants of this module. The ``retry_after`` is carried
    only for a temporary rejection whose valid wait was read; it is None for
    every other outcome, so the caller never invents a delay of its own.

    The request address carries the bot token, so the address itself is
    never written to the log; only the stable outcome words and the masked
    exception class reach the events logger.
    """
    base = session if session is not None else requests
    url = "%s/bot%s/sendMessage" % (TELEGRAM_BASE_URL, secrets.telegram_bot_token)
    try:
        response = base.post(
            url,
            json={"chat_id": secrets.telegram_chat_id, "text": text},
            timeout=settings.request_timeout_seconds,
        )
    except requests.exceptions.ConnectTimeout as exc:
        # No connection was established, so the message was not transmitted
        # to Telegram. The only safe record for this outcome is that nothing
        # was sent.
        events.error("telegram send", exc)
        events.send_outcome(DELIVERY_NOT_SENT, "reason=connect_timeout")
        return DELIVERY_NOT_SENT, None
    except requests.exceptions.Timeout as exc:
        # A read timeout means the message may already have reached Telegram,
        # so the attempt is not proven untransmitted.
        events.error("telegram send", exc)
        events.send_outcome(DELIVERY_UNCONFIRMED, "reason=read_timeout")
        return DELIVERY_UNCONFIRMED, None
    except requests.exceptions.ConnectionError as exc:
        # A reset or a generic connection failure cannot be proven not to have
        # transmitted the message, so it is recorded as unconfirmed.
        events.error("telegram send", exc)
        events.send_outcome(DELIVERY_UNCONFIRMED, "reason=connection_error")
        return DELIVERY_UNCONFIRMED, None
    except requests.exceptions.RequestException as exc:
        events.error("telegram send", exc)
        events.send_outcome(DELIVERY_UNCONFIRMED, "reason=request_failed")
        return DELIVERY_UNCONFIRMED, None

    outcome, retry_after = classify_telegram_answer(response)
    detail = "reason=%s" % retry_after
    if outcome == DELIVERY_REJECTED_RETRYABLE and retry_after is not None:
        detail += " retry_after=%d" % retry_after
    events.send_outcome(outcome, detail)
    return outcome, retry_after


def send_telegram_report(
    text: str,
    settings: Settings,
    secrets: Secrets,
    events: "MonitorLogger",
    session: Any = None,
) -> str:
    """Send one report to Telegram and return the outcome of the attempt.

    The retry loop is owned by :func:`deliver_telegram_report`, which reuses
    this single attempt. The returned string is one of the ``DELIVERY_*``
    constants of this module.
    """
    return _send_once(text, settings, secrets, events, session)[0]


def deliver_telegram_report(
    text: str,
    settings: Settings,
    secrets: Secrets,
    events: "MonitorLogger",
    estimate_ms: int,
    session: Any = None,
    monotonic: Optional[Callable[[], float]] = None,
    sleep: Optional[Callable[[float], None]] = None,
) -> str:
    """Send a report and retry it only when it is safe to do so.

    A retry is made only after a ``NOT_SENT`` answer (proven untransmitted) or
    a ``REJECTED_RETRYABLE`` answer (a confirmed temporary rejection with an
    optional ``retry_after``). A ``REJECTED_PERMANENT`` answer, an
    ``UNCONFIRMED`` answer, and a delivered answer are never retried.

    The wait before a retry is the configured delay for that attempt, or the
    Telegram ``retry_after`` when one is given. A ``retry_after`` is never
    shortened to a configured delay. The waits are measured with the
    monotonic counter, so the wall clock of the computer is never read.

    A report belongs to the hour it was read. When the next wait would end
    after the next UTC hour boundary of the estimate, no wait and no retry
    happen; the delivery is recorded as failed with the reason
    ``retry_window_exceeded`` so a stale report is never sent into the next
    hour.

    The total number of attempts never exceeds ``max_retries + 1``. The
    returned string is one of the ``DELIVERY_*`` constants of this module.
    """
    delays = settings.retry_delays_seconds
    maximum_retries = min(settings.max_retries, len(delays))
    counter = monotonic if monotonic is not None else time.monotonic
    wait = sleep if sleep is not None else time.sleep
    next_boundary_ms = next_interval_boundary(estimate_ms, 30)

    attempts = 0
    while True:
        attempt = attempts + 1
        started = counter()
        outcome, retry_after = _send_once(
            text, settings, secrets, events, session
        )
        if outcome == DELIVERY_DELIVERED:
            return DELIVERY_DELIVERED
        if outcome not in (DELIVERY_NOT_SENT, DELIVERY_REJECTED_RETRYABLE):
            # A permanent rejection and an unconfirmed outcome are never
            # retried, so the report of this hour is not resent.
            events.cancellation(
                "delivery_failed", "reason=%s attempts=%d" % (outcome, attempt)
            )
            return outcome
        if attempts >= maximum_retries:
            events.cancellation(
                "delivery_failed",
                "reason=retries_exhausted attempts=%d" % attempt,
            )
            return DELIVERY_FAILED

        retry = attempts + 1
        # A temporary rejection that carries a valid retry_after waits it,
        # never shortened to a configured delay; every other retryable answer
        # waits the configured delay for that attempt.
        delay_seconds = retry_after if retry_after is not None else delays[retry - 1]
        # The estimate of the Binance time moves forward with the monotonic
        # counter, so the moment a retry wait would end is the estimate taken
        # when this attempt started plus the wait itself.
        finish_ms = (
            estimate_ms + int((counter() - started) * 1000) + delay_seconds * 1000
        )
        if finish_ms > next_boundary_ms:
            events.cancellation(
                "delivery_failed",
                "reason=retry_window_exceeded attempt=%d wait_seconds=%d"
                % (retry, delay_seconds),
            )
            return DELIVERY_FAILED

        wait(delay_seconds)
        attempts = retry


# ---------------------------------------------------------------------------
# Telegram menu and manual analysis trigger
# ---------------------------------------------------------------------------


def set_telegram_menu(secrets: Any) -> None:
    """Install the live bot menu so no dead command stays visible.

    Only /analyze (manual full flow) and /help are installed. Anything else
    that a previous bot version may have registered (for example /start and
    /status with no handler behind them) is replaced and no longer shown to
    users. Telegram scopes the menu to the default scope (all private chats).
    """
    url = "%s/bot%s/setMyCommands" % (TELEGRAM_BASE_URL, secrets.telegram_bot_token)
    payload = {"commands": [{"command": name, "description": desc} for name, desc in TELEGRAM_MENU_COMMANDS]}
    try:
        requests.post(url, json=payload, timeout=10)
    except requests.exceptions.RequestException:
        # The menu is a convenience only; it never blocks the run.
        pass


def build_analyze_keyboard() -> Dict[str, Any]:
    """Inline keyboard with a single manual ``Analisis sekarang`` button."""
    return {
        "inline_keyboard": [
            [
                {
                    "text": TELEGRAM_BUTTON_ANALYZE_NOW,
                    "callback_data": "analyze_now",
                }
            ]
        ]
    }


def send_analyze_menu(
    chat_id: int,
    secrets: Any,
    session: Any = None,
) -> None:
    """Send one message that carries the manual ``Analisis sekarang`` button.

    The menu is optional: a failure is swallowed so the analysis run can
    continue without it. No secret is logged.
    """
    base = session if session is not None else requests
    url = "%s/bot%s/sendMessage" % (TELEGRAM_BASE_URL, secrets.telegram_bot_token)
    body = {
        "chat_id": chat_id,
        "text": "Klik tombol di bawah untuk menjalankan laporan dan analisis sekarang (di luar jadwal jam UTC).",
        "reply_markup": build_analyze_keyboard(),
    }
    try:
        base.post(url, json=body, timeout=10)
    except requests.exceptions.RequestException:
        pass


def is_analyze_command(text: str) -> bool:
    """Return True when ``text`` is exactly the manual analysis command."""
    return text.strip() == TELEGRAM_COMMAND_ANALYZE


def is_help_command(text: str) -> bool:
    """Return True when ``text`` is exactly the help command."""
    return text.strip() == TELEGRAM_COMMAND_HELP


class InstanceLockError(Exception):
    """Raised when the single-instance lock cannot be taken."""


class InstanceLock:
    """A cross-process lock that is held for the life of the process.

    On POSIX the whole file is locked with ``fcntl.flock``. On Windows the
    first byte of the file is locked with ``msvcrt.locking``, which locks from
    the current file position, so the position is set before every call. The
    lock file holds no secret. The lock is released when the file descriptor
    is closed, so it is also released when the process ends.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._descriptor: Optional[int] = None

    @property
    def held(self) -> bool:
        """Report whether this object currently holds the lock."""
        return self._descriptor is not None

    def acquire(self) -> None:
        """Take the lock without waiting.

        Raises InstanceLockError when another process already holds it or
        when the lock file cannot be opened.
        """
        if self._descriptor is not None:
            return
        try:
            descriptor = os.open(
                str(self.path),
                os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0),
                0o600,
            )
        except OSError as exc:
            raise InstanceLockError(
                "the lock file cannot be opened: %s (%s)"
                % (self.path, exc.__class__.__name__)
            )
        try:
            self._lock(descriptor)
        except OSError as exc:
            os.close(descriptor)
            raise InstanceLockError(
                "another instance already holds the lock: %s (%s)"
                % (self.path, exc.__class__.__name__)
            )
        self._descriptor = descriptor
        self._record_holder()

    def release(self) -> None:
        """Release the lock. Calling it more than once is harmless."""
        descriptor = self._descriptor
        if descriptor is None:
            return
        self._descriptor = None
        try:
            self._unlock(descriptor)
        except OSError:
            pass
        finally:
            os.close(descriptor)

    def _lock(self, descriptor: int) -> None:
        if os.name == "nt":
            import msvcrt

            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, LOCK_BYTE_COUNT)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(self, descriptor: int) -> None:
        if os.name == "nt":
            import msvcrt

            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, LOCK_BYTE_COUNT)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_UN)

    def _record_holder(self) -> None:
        """Write the owning process id beside the locked byte.

        The information helps an operator identify the process that holds the
        lock. It is written next to the locked byte so that the lock itself
        is never overwritten, and a failure to write it is not fatal.
        """
        descriptor = self._descriptor
        if descriptor is None:
            return
        try:
            os.lseek(descriptor, LOCK_BYTE_COUNT, os.SEEK_SET)
            os.write(descriptor, ("%d\n" % os.getpid()).encode("ascii"))
        except OSError:
            pass


class ShutdownRequested(Exception):
    """Raised when the operator asks the program to stop."""


@contextlib.contextmanager
def shutdown_on_signal() -> Iterator[None]:
    """Turn SIGINT and SIGTERM into a clean shutdown request.

    The previous handlers are restored when the block ends. A platform that
    does not offer one of the signals is skipped.
    """
    installed: List[Tuple[int, Any]] = []

    def request_shutdown(number: int, frame: Any) -> None:
        raise ShutdownRequested("received signal %d" % number)

    for name in ("SIGINT", "SIGTERM"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            previous = signal.signal(number, request_shutdown)
        except (OSError, ValueError):
            continue
        installed.append((number, previous))
    try:
        yield
    finally:
        for number, previous in installed:
            signal.signal(number, previous)


# ---------------------------------------------------------------------------
# Runtime prerequisites
# ---------------------------------------------------------------------------


def ensure_python_version(version_info: Optional[Sequence[int]] = None) -> None:
    """Reject interpreters older than MINIMUM_PYTHON_VERSION."""
    current = (
        tuple(version_info[:3]) if version_info is not None else tuple(sys.version_info[:3])
    )
    if current < MINIMUM_PYTHON_VERSION:
        raise ConfigurationError(
            "Python %d.%d or newer is required; this interpreter is Python %d.%d.%d. "
            "The program stops with exit code %d."
            % (
                MINIMUM_PYTHON_VERSION[0],
                MINIMUM_PYTHON_VERSION[1],
                current[0],
                current[1],
                current[2],
                EXIT_CODE_INVALID_CONFIGURATION,
            )
        )


@dataclass(frozen=True)
class RunOptions:
    """Runtime options selected on the command line."""

    once: bool = False
    manual: bool = False


def parse_arguments(argv: Optional[Sequence[str]] = None) -> RunOptions:
    """Parse the command line. Only '--once' and '--manual' are accepted."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    once = False
    manual = False
    for argument in arguments:
        if argument == "--once":
            once = True
        elif argument == "--manual":
            manual = True
        else:
            raise ConfigurationError(
                "unsupported argument '%s'; usage: python main.py [--once | --manual]"
                % argument
            )
    return RunOptions(once=once, manual=manual)


# ---------------------------------------------------------------------------
# Startup sequence and exit codes
# ---------------------------------------------------------------------------


@dataclass
class RunContext:
    """Everything the run phase needs, gathered by the startup sequence."""

    options: RunOptions
    settings: Settings
    secrets: Secrets
    events: "MonitorLogger"
    store: RuntimeStateStore
    binance: BinanceClient
    # The Telegram POST session of the run. It defaults to None, which makes the
    # delivery use the standard library client; tests inject a stand-in so a
    # round that reaches the report never contacts the real network.
    telegram_session: Any = None
    # Optional hook called after a report is successfully delivered. It receives
    # (report_text, reference_time, estimate_ms) and may start an analysis flow.
    # It must return None or an int exit code; a failure here never cancels the
    # delivered report.
    post_report_hook: Optional[Callable[[str, datetime, int], Optional[int]]] = None
    # The durable analyzer state store, created once at startup and shared by
    # every manual analysis trigger. Imported lazily to avoid an import cycle
    # with the analyzer package.
    analyzer_store: Any = None
    # The Telegram receiver used by the analyzer, created once at startup so a
    # manual /analyze trigger reuses the same lock and state as the hourly run.
    analyzer_receiver: Any = None
    # The analyzer settings, loaded once at startup and shared by every manual
    # trigger. Imported lazily to avoid an import cycle with the analyzer
    # package.
    analyzer_settings: Any = None
    # The analyzer secrets, loaded once at startup and shared by every manual
    # trigger. Imported lazily to avoid an import cycle with the analyzer
    # package.
    analyzer_secrets: Any = None

    @property
    def state(self) -> RuntimeState:
        """The current control state. The store is the single owner of it."""
        return self.store.state


# A runner performs the work of one mode. The seam keeps the startup sequence
# testable without a Binance connection and gives the later pipeline tasks a
# single place to plug into.
Runner = Callable[[RunContext], int]


def run_round(context: RunContext, binance_time: BinanceTime) -> int:
    """Perform one monitoring round with the official time of that round.

    The official time is already read and validated when this is reached. The
    contract catalogue and the full market summary are fetched here, so only
    the monitored contracts of the current round can reach the ranking. A
    failure cancels the round and nothing is sent. The start and the end of
    the check are recorded through the round events.
    """
    mode = "once" if context.options.once else "routine"
    reference_time = binance_time.reference_datetime()
    started = context.binance.monotonic()
    context.events.check_started(mode, format_report_timestamp(reference_time))
    try:
        code, report_text, ms_est = build_round_report(
            context, binance_time, reference_time
        )
        if code != EXIT_CODE_SUCCESS:
            return code
        if report_text is None:
            return EXIT_CODE_RUNTIME_FAILURE
        code = _deliver_report_text(
            context, report_text, reference_time, ms_est or 0
        )
        return code
    finally:
        context.events.check_finished(
            "completed", context.binance.monotonic() - started
        )


def build_round_report(
    context: RunContext, binance_time: BinanceTime, reference_time: datetime
) -> Tuple[int, Optional[str], Optional[int]]:
    """Build the round report text without delivering it.

    Returns ``(EXIT_CODE_*, report_text, estimate_ms)``. A cancelled round
    yields a failure code and ``None`` text so the caller never sends a partial
    report. The estimate is taken at the moment the market summary answer
    arrived, so it anchors every later freshness and delivery computation.
    """
    try:
        contracts = fetch_eligible_contracts(
            context.binance, context.settings.excluded_assets
        )
    except BinanceHalt:
        raise
    except BinanceError as error:
        context.events.cancellation(
            "exchange_info_unavailable",
            "reason=%s" % getattr(error, "reason", type(error).__name__),
        )
        return EXIT_CODE_RUNTIME_FAILURE, None, None

    context.events.eligible_pair_count(len(contracts))

    try:
        summary = fetch_market_snapshot(context.binance, contracts)
    except BinanceHalt:
        raise
    except BinanceError as error:
        context.events.cancellation(
            "market_summary_unavailable",
            "reason=%s" % getattr(error, "reason", type(error).__name__),
        )
        return EXIT_CODE_RUNTIME_FAILURE, None, None

    snapshots = summary.snapshots
    candidates = select_ranking_candidates(
        snapshots, context.settings.min_quote_volume_usdt
    )
    context.events.filtered_pair_count(len(candidates), len(snapshots) - len(candidates))

    estimate_ms = binance_time.estimate_ms(summary.received_monotonic)
    try:
        freshness = check_snapshot_freshness(
            snapshots,
            candidates,
            estimate_ms,
            context.settings.max_data_age_minutes,
        )
    except FreshnessError as error:
        context.binance.cancel_round(error)
        context.events.cancellation(
            "market_summary_stale",
            "reason=%s" % error.reason,
        )
        return EXIT_CODE_RUNTIME_FAILURE, None, None

    context.events.snapshot_freshness(freshness)

    try:
        ranking = rank_candidates(candidates)
    except RankingError as error:
        context.binance.cancel_round(error)
        context.events.cancellation(
            "ranking_unavailable",
            "reason=%s" % error.reason,
        )
        return EXIT_CODE_RUNTIME_FAILURE, None, None

    context.events.ranked_results("strongest", [_ranked_entry(c) for c in ranking.strongest])
    context.events.ranked_results("weakest", [_ranked_entry(c) for c in ranking.weakest])

    try:
        report_text = build_report(ranking, reference_time)
    except ReportError as error:
        context.binance.cancel_round(error)
        context.events.cancellation(
            "report_unavailable",
            "reason=%s" % error.reason,
        )
        return EXIT_CODE_RUNTIME_FAILURE, None, None

    context.events.report_built(
        len(report_text), format_report_timestamp(reference_time)
    )
    return EXIT_CODE_SUCCESS, report_text, estimate_ms


def _deliver_report_text(
    context: RunContext,
    report_text: str,
    reference_time: datetime,
    estimate_ms: int,
) -> int:
    """Deliver one report text and return the exit code of the delivery."""
    outcome = deliver_telegram_report(
        report_text,
        context.settings,
        context.secrets,
        context.events,
        estimate_ms,
        session=context.telegram_session,
        monotonic=context.binance.monotonic,
        sleep=context.binance.sleep,
    )
    if outcome != DELIVERY_DELIVERED:
        return EXIT_CODE_RUNTIME_FAILURE
    if context.post_report_hook is not None:
        hook_outcome = context.post_report_hook(report_text, reference_time, estimate_ms)
        if hook_outcome is not None and hook_outcome != EXIT_CODE_SUCCESS:
            context.events.error("post report hook", "exit_code=%s" % hook_outcome)
    return EXIT_CODE_SUCCESS


def run_once(context: RunContext) -> int:
    """Run a single monitoring round.

    The official server time is read immediately before the round, so a stored
    HTTP 429 wait is honoured first and the one-shot mode never waits for an
    hour boundary.
    """
    context.binance.begin_round()
    try:
        binance_time = fetch_server_time(context.binance)
    except BinanceHalt:
        raise
    except BinanceError as error:
        context.events.cancellation(
            "server_time_unavailable",
            "reason=%s" % getattr(error, "reason", type(error).__name__),
        )
        return EXIT_CODE_RUNTIME_FAILURE
    return run_round(context, binance_time)


def _start_telegram_poller(
    context: RunContext, stop_event: threading.Event
) -> threading.Thread:
    """Start a background thread that polls Telegram for manual triggers.

    The thread runs independently of the hourly schedule so a ``/analyze``
    command or the ``Analisis sekarang`` button can be handled at any time,
    not only between hourly rounds. Every failure is swallowed so the hourly
    service never dies because of a Telegram polling hiccup.
    """

    def loop() -> None:
        while not stop_event.is_set():
            try:
                poll_telegram_updates(context, long_poll_seconds=5)
            except Exception as exc:  # noqa: BLE001
                context.events.error(
                    "telegram poller", sanitize_exception(exc, context.events.redactor)
                )
            stop_event.wait(5.0)

    thread = threading.Thread(target=loop, name="telegram-poller", daemon=True)
    thread.start()
    return thread


def run_routine(context: RunContext) -> int:
    scheduler = BinanceTimeScheduler(context.binance, context.events)
    current = scheduler.synchronize()
    while True:
        boundary_ms = scheduler.next_boundary_ms(current)
        context.binance.begin_round()
        try:
            current = scheduler.wait_for_boundary(boundary_ms, current)
        except BinanceHalt:
            raise
        except BinanceError as error:
            context.events.cancellation(
                "server_time_unavailable",
                "reason=%s" % getattr(error, "reason", type(error).__name__),
            )
            # The time anchor is stale now, so it is read again before the
            # next boundary is computed. The read is repeated until it
            # succeeds, so a network outage does not stop the service.
            current = scheduler.synchronize()
            continue
        run_round(context, current)
        # Poll Telegram for manual triggers between rounds. A failure here is
        # logged but never stops the hourly service.
        try:
            poll_telegram_updates(context, long_poll_seconds=0)
        except Exception as exc:  # noqa: BLE001
            context.events.error("telegram poll", sanitize_exception(exc, context.events.redactor))


def main(argv: Optional[Sequence[str]] = None, runner: Optional[Runner] = None) -> int:
    """Program entry point. Returns the process exit code.

    The startup order is fixed: Python version guard, settings, secrets,
    state, the 418 marker check, and the single-instance lock. No Binance
    request is made before the 418 marker check has completed.

    An operator signal during the startup or during the run ends the program
    with exit code 0 and releases the lock.
    """
    lock = InstanceLock(INSTANCE_LOCK_FILE)
    try:
        with shutdown_on_signal():
            return start(argv, runner, lock)
    except (ShutdownRequested, KeyboardInterrupt):
        print("Shutdown requested. The program stopped cleanly.", file=sys.stderr)
        return EXIT_CODE_SUCCESS
    finally:
        lock.release()


def start(argv: Optional[Sequence[str]], runner: Optional[Runner], lock: InstanceLock) -> int:
    """Run the startup sequence and then the selected mode."""
    try:
        ensure_python_version()
    except ConfigurationError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_CODE_INVALID_CONFIGURATION

    try:
        options = parse_arguments(argv)
    except ConfigurationError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_CODE_INVALID_CONFIGURATION

    try:
        settings = load_default_settings()
    except ConfigurationError as exc:
        print("configuration error: %s" % exc, file=sys.stderr)
        return EXIT_CODE_INVALID_CONFIGURATION

    try:
        secrets = load_default_secrets()
    except ConfigurationError as exc:
        print("secrets error: %s" % exc, file=sys.stderr)
        return EXIT_CODE_INVALID_CONFIGURATION

    try:
        state = load_default_state()
    except ConfigurationError as exc:
        print("state error: %s" % exc, file=sys.stderr)
        return EXIT_CODE_INVALID_CONFIGURATION

    try:
        setup = configure_logging(settings, secrets)
    except OSError as exc:
        print("logging error: %s" % exc, file=sys.stderr)
        return EXIT_CODE_RUNTIME_FAILURE

    store = RuntimeStateStore(path=STATE_FILE, state=state)

    setup.events.info(
        "startup validated",
        "mode=%s excluded_assets=%d log_retention_files=%d"
        % (
            "--once" if options.once else "routine",
            len(settings.excluded_assets),
            settings.log_retention_files,
        ),
    )

    if state.binance_418_halt:
        setup.events.info(
            "binance 418 halt active",
            "mode=%s blocked_at_utc=%s blocked_until_utc=%s"
            % (
                "--once" if options.once else "routine",
                format_utc_timestamp(state.blocked_at_utc),
                format_utc_timestamp(state.blocked_until_utc),
            ),
        )
        print(
            "The Binance HTTP 418 marker is active in state.json. No market "
            "request was made. The owner must clear the marker after review.",
            file=sys.stderr,
        )
        return EXIT_CODE_BINANCE_418_HALT

    try:
        lock.acquire()
    except InstanceLockError as exc:
        setup.events.info("instance lock unavailable", "reason=%s" % exc)
        print(
            "Another instance already holds the lock; no check was run.",
            file=sys.stderr,
        )
        return EXIT_CODE_RUNTIME_FAILURE

    setup.events.info(
        "instance lock acquired",
        "mode=%s" % ("--once" if options.once else "routine"),
    )

    context = RunContext(
        options=options,
        settings=settings,
        secrets=secrets,
        events=setup.events,
        store=store,
        binance=BinanceClient(settings, store, setup.events),
    )
    selected = run_once if options.once else run_routine
    if runner is not None:
        selected = runner

    # Install the live menu so dead commands from older bot versions are
    # replaced by the single working /analyze trigger.
    set_telegram_menu(secrets)

    # Wire the automatic analysis flow into every delivered report. The hook
    # never blocks delivery: if analysis setup fails, the hourly report still
    # reaches Telegram. A background Telegram poller is also started so a
    # manual /analyze command or button click can be handled at any time,
    # not only between hourly rounds.
    poll_stop: Optional[threading.Event] = None
    if options.manual or not options.once:
        try:
            (
                context.analyzer_store,
                context.analyzer_receiver,
                context.analyzer_settings,
                context.analyzer_secrets,
            ) = _create_analyzer_parts(settings, secrets, setup.events)
        except Exception as exc:  # noqa: BLE001
            context.events.error(
                "analyzer setup", sanitize_exception(exc, setup.events.redactor)
            )
        context.post_report_hook = _make_post_report_hook(context)
        poll_stop = threading.Event()
        _start_telegram_poller(context, poll_stop)

    try:
        return selected(context)
    except BinanceHalt:
        # The halt marker was already stored by the client. The program stops
        # with the documented exit code and is never restarted automatically.
        print(
            "Binance answered with HTTP 418. The local halt marker was stored "
            "and no further request was made.",
            file=sys.stderr,
        )
        return EXIT_CODE_BINANCE_418_HALT
    finally:
        if poll_stop is not None:
            poll_stop.set()


# ---------------------------------------------------------------------------
# Manual analysis trigger and chat listener
# ---------------------------------------------------------------------------


def _create_analyzer_parts(
    settings: Settings, secrets: Secrets, events: "MonitorLogger"
) -> Tuple[Any, Any]:
    """Create the analyzer state store and Telegram receiver shared by all runs.

    Imported lazily here because the analyzer package imports ``main``, which
    would otherwise create an import cycle.
    """
    from analyzer.settings import (
        AnalyzerSecretRedactor,
        AnalyzerSettings,
        AnalyzerSecrets,
        load_default_analyzer_settings,
        load_default_analyzer_secrets,
    )
    from analyzer.telegram_receiver import (
        AnalyzerStateStore,
        TelegramReceiver,
        TelegramReceiverLock,
        receiver_lock_path,
    )

    analyzer_settings: AnalyzerSettings = load_default_analyzer_settings()
    analyzer_secrets: AnalyzerSecrets = load_default_analyzer_secrets()
    redactor = AnalyzerSecretRedactor(
        telegram_bot_token=analyzer_secrets.telegram_bot_token,
        ai_api_key=analyzer_secrets.ai_api_key,
    )
    store = AnalyzerStateStore(
        project_path("analyzer_state.json"),
        redactor=redactor,
    )
    lock = TelegramReceiverLock(receiver_lock_path(analyzer_secrets.telegram_bot_token))
    lock.acquire()
    receiver = TelegramReceiver(
        analyzer_settings,
        analyzer_secrets,
        store,
        lock=lock,
    )
    return store, receiver, analyzer_settings, analyzer_secrets


def _make_post_report_hook(context: RunContext) -> Callable[[str, datetime, int], Optional[int]]:
    """Return the hook that starts analysis right after a report is delivered."""

    def hook(report_text: str, reference_time: datetime, estimate_ms: int) -> Optional[int]:
        return run_analysis_flow(
            context,
            report_text=report_text,
            reference_time=reference_time,
            estimate_ms=estimate_ms,
        )

    return hook


def run_analysis_flow(
    context: RunContext,
    *,
    report_text: str,
    reference_time: datetime,
    estimate_ms: int,
) -> Optional[int]:
    """Run the analyzer over one report and deliver its signal replies.

    This is the shared seam for both the automatic post-report flow and the
    manual ``/analyze`` trigger. A failure here never cancels the report that
    was already delivered.
    """
    if context.analyzer_receiver is None or context.analyzer_store is None:
        context.events.error(
            "analysis flow", "reason=analyzer_parts_not_ready"
        )
        return EXIT_CODE_RUNTIME_FAILURE

    if context.analyzer_settings is None or context.analyzer_secrets is None:
        context.events.error(
            "analysis flow", "reason=analyzer_config_not_ready"
        )
        return EXIT_CODE_RUNTIME_FAILURE

    from analyzer.orchestrator import process_authorized_message
    from analyzer.settings import AnalyzerSecretRedactor

    redactor = AnalyzerSecretRedactor(
        telegram_bot_token=context.analyzer_secrets.telegram_bot_token,
        ai_api_key=context.analyzer_secrets.ai_api_key or "",
    )

    try:
        message = _build_authorized_message(
            context,
            report_text=report_text,
            received_time=reference_time,
        )
    except Exception as exc:  # noqa: BLE001
        context.events.error(
            "analysis flow", sanitize_exception(exc, redactor)
        )
        return EXIT_CODE_RUNTIME_FAILURE

    try:
        result = process_authorized_message(
            message,
            settings=context.analyzer_settings,
            secrets=context.analyzer_secrets,
            receiver=context.analyzer_receiver,
            binance_session=context.telegram_session,
            ai_session=context.telegram_session,
        )
    except Exception as exc:  # noqa: BLE001
        context.events.error(
            "analysis flow", sanitize_exception(exc, redactor)
        )
        return EXIT_CODE_RUNTIME_FAILURE

    context.events.info(
        "analysis flow finished",
        "update_id=%d status=%s ai_calls=%d"
        % (result.update_id, result.status, result.ai_calls_made),
    )
    return EXIT_CODE_SUCCESS


def _build_authorized_message(
    context: RunContext,
    *,
    report_text: str,
    received_time: datetime,
) -> Any:
    """Build an ``AuthorizedTelegramMessage`` carrying one built report.

    Imported lazily because the analyzer package imports ``main``.
    """
    from analyzer.telegram_receiver import AuthorizedTelegramMessage

    # Use the epoch-milliseconds of the received time as the update_id so every
    # trigger gets its own record in the state store and is never treated as a
    # duplicate of a previous one.
    update_id = int(received_time.timestamp() * 1000)

    return AuthorizedTelegramMessage(
        update_id=update_id,
        chat_id=context.secrets.telegram_chat_id,
        user_id=context.secrets.telegram_chat_id,
        message_id=1,
        text=report_text,
        telegram_message_time=received_time,
        received_time=received_time,
    )


def poll_telegram_updates(
    context: RunContext,
    *,
    long_poll_seconds: int = 0,
) -> None:
    """Poll Telegram once and process any authorized manual trigger.

    Accepts the ``/analyze`` command and the ``Analisis sekarang`` button
    callback. Every accepted trigger runs the full report + analysis flow
    immediately, outside the hourly schedule.
    """
    if context.analyzer_receiver is None:
        return

    from analyzer.orchestrator import process_authorized_message
    from analyzer.settings import AnalyzerSecretRedactor

    if context.analyzer_secrets is None:
        return

    redactor = AnalyzerSecretRedactor(
        telegram_bot_token=context.analyzer_secrets.telegram_bot_token,
        ai_api_key=context.analyzer_secrets.ai_api_key or "",
    )

    try:
        messages = context.analyzer_receiver.poll_once(
            long_poll_seconds=long_poll_seconds
        )
    except Exception as exc:  # noqa: BLE001
        context.events.error(
            "telegram poll", sanitize_exception(exc, redactor)
        )
        return

    for msg in messages:
        text = msg.text or ""
        if not (is_analyze_command(text) or is_help_command(text)):
            continue

        if is_help_command(text):
            try:
                context.analyzer_receiver.send_reply(
                    msg.chat_id,
                    msg.message_id,
                    TELEGRAM_HELP_TEXT,
                )
            except Exception:  # noqa: BLE001
                pass
            continue

        # Build the full report first, then run analysis over it. Delivery
        # failures of either message are logged but never stop the listener.
        try:
            context.binance.begin_round()
            binance_time = fetch_server_time(context.binance)
        except Exception as exc:  # noqa: BLE001
            context.events.error(
                "manual flow server time", sanitize_exception(exc, redactor)
            )
            continue

        reference_time = binance_time.reference_datetime()
        try:
            code, report_text, ms_est = build_round_report(
                context, binance_time, reference_time
            )
        except Exception as exc:  # noqa: BLE001
            context.events.error(
                "manual flow report", sanitize_exception(exc, redactor)
            )
            continue

        if code != EXIT_CODE_SUCCESS or report_text is None:
            context.events.cancellation(
                "manual flow report", "reason=build_failed code=%s" % code
            )
            continue

        try:
            deliver_outcome = _deliver_report_text(
                context, report_text, reference_time, ms_est or 0
            )
        except Exception as exc:  # noqa: BLE001
            context.events.error(
                "manual flow delivery", sanitize_exception(exc, redactor)
            )
            continue

        if deliver_outcome != EXIT_CODE_SUCCESS:
            continue

        try:
            run_analysis_flow(
                context,
                report_text=report_text,
                reference_time=reference_time,
                estimate_ms=ms_est or 0,
            )
        except Exception as exc:  # noqa: BLE001
            context.events.error(
                "manual flow analysis", sanitize_exception(exc, redactor)
            )


if __name__ == "__main__":
    sys.exit(main())

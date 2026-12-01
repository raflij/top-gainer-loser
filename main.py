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
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Fixed program values. These are code constants, not settings.
# ---------------------------------------------------------------------------

TOP_N = 5
BOTTOM_N = 5
MIN_RANKED_PAIRS = 10
TELEGRAM_MAX_CHARS = 4096
CLOCK_SKEW_TOLERANCE_MS = 1000
STARTUP_SYNC_RETRY_SECONDS = 60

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
    if check_interval_minutes != 60:
        raise ConfigurationError(
            "setting 'check_interval_minutes' must be 60 (hourly UTC checks)"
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
    return Secrets(
        telegram_bot_token=values["telegram_bot_token"],
        telegram_chat_id=values["telegram_chat_id"],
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
        self._redactor = redactor

    def _write(self, level: int, event: str, detail: str = "") -> None:
        message = event if not detail else "%s | %s" % (event, detail)
        self._logger.log(level, self._redactor.redact(message))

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

    def filtered_pair_count(self, count: int) -> None:
        """Record how many contracts remained after the numeric filters."""
        self._write(logging.INFO, "filtered pairs", "count=%d" % count)

    def ranked_results(self, entries: Sequence[Dict[str, str]]) -> None:
        """Record the ranked contracts.

        Every entry carries the symbol and the already formatted change,
        price, and volume. Raw request or response text is never accepted.
        """
        for position, entry in enumerate(entries, start=1):
            self._write(
                logging.INFO,
                "ranked result",
                "position=%d symbol=%s change=%s price=%s volume=%s"
                % (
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
            "context=%s reason=%s" % (context, sanitize_exception(exception, self._redactor)),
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
# Single-instance lock
# ---------------------------------------------------------------------------

# The number of bytes that are locked on Windows. The first byte of the lock
# file carries the lock; the owner information is written beside it.
LOCK_BYTE_COUNT = 1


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


def parse_arguments(argv: Optional[Sequence[str]] = None) -> RunOptions:
    """Parse the command line. Only '--once' is accepted."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    once = False
    for argument in arguments:
        if argument == "--once":
            once = True
        else:
            raise ConfigurationError(
                "unsupported argument '%s'; usage: python main.py [--once]" % argument
            )
    return RunOptions(once=once)


# ---------------------------------------------------------------------------
# Startup sequence and exit codes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunContext:
    """Everything the run phase needs, gathered by the startup sequence."""

    options: RunOptions
    settings: Settings
    secrets: Secrets
    state: RuntimeState
    events: "MonitorLogger"


# A runner performs the work of one mode. The seam keeps the startup sequence
# testable without a Binance connection and gives the later pipeline tasks a
# single place to plug into.
Runner = Callable[[RunContext], int]


def run_once(context: RunContext) -> int:
    """Run a single monitoring round.

    The market pipeline is delivered by the later scheduled work items, so the
    one-shot mode cannot report yet. The startup sequence is already complete
    when this is reached.
    """
    # ponytail: the round pipeline lands with the Binance client and the
    # Telegram sender; replace this body with the shared run_round() call.
    context.events.info("round pipeline unavailable", "mode=once")
    return EXIT_CODE_RUNTIME_FAILURE


def run_routine(context: RunContext) -> int:
    """Run the routine hourly monitoring loop.

    The hourly schedule and the round pipeline are delivered by the later
    scheduled work items.
    """
    # ponytail: the routine loop lands with the scheduler; replace this body
    # with the hourly boundary loop.
    context.events.info("round pipeline unavailable", "mode=routine")
    return EXIT_CODE_RUNTIME_FAILURE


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
        state=state,
        events=setup.events,
    )
    selected = run_once if options.once else run_routine
    if runner is not None:
        selected = runner
    return selected(context)


if __name__ == "__main__":
    sys.exit(main())

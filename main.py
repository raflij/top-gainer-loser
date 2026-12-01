"""Binance Futures Market Monitor.

Read-only market monitor for Binance USDⓈ-M USDT-margined perpetual contracts.
Every monitoring round uses three Binance REST requests (server time,
exchange information, and the all-symbol 24h ticker), ranks the five strongest
and five weakest 24h percentage movers, and publishes one plain-text Telegram
report per fully successful hourly UTC round.

No Binance account API key, no trading, and no market data storage are used.
"""

import json
import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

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


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Program entry point. Returns the process exit code."""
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
        load_default_secrets()
    except ConfigurationError as exc:
        print("secrets error: %s" % exc, file=sys.stderr)
        return EXIT_CODE_INVALID_CONFIGURATION

    try:
        load_default_state()
    except ConfigurationError as exc:
        print("state error: %s" % exc, file=sys.stderr)
        return EXIT_CODE_INVALID_CONFIGURATION

    print(
        "Configuration validated. The monitoring pipeline is not implemented yet "
        "(mode: %s, excluded assets: %d)."
        % ("--once" if options.once else "routine", len(settings.excluded_assets))
    )
    return EXIT_CODE_RUNTIME_FAILURE


if __name__ == "__main__":
    sys.exit(main())

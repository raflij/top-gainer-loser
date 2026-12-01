"""Binance Futures Market Monitor.

Read-only market monitor for Binance USDⓈ-M USDT-margined perpetual contracts.
Every monitoring round uses three Binance REST requests (server time,
exchange information, and the all-symbol 24h ticker), ranks the five strongest
and five weakest 24h percentage movers, and publishes one plain-text Telegram
report per fully successful hourly UTC round.

No Binance account API key, no trading, and no market data storage are used.
"""

import json
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple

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

    print(
        "Configuration validated. The monitoring pipeline is not implemented yet "
        "(mode: %s, excluded assets: %d)."
        % ("--once" if options.once else "routine", len(settings.excluded_assets))
    )
    return EXIT_CODE_RUNTIME_FAILURE


if __name__ == "__main__":
    sys.exit(main())

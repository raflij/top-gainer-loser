"""Deterministic pure parser and timestamp validator for legacy market reports."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re
from typing import Callable, Dict, List, Optional, Set, Tuple

import main

MAX_FUTURE_SKEW_SECONDS = 120
REQUIRED_ENTRIES_PER_GROUP = 5

_MONTH_NAME_TO_NUMBER: Dict[str, int] = {
    name: index for index, name in enumerate(main.INDONESIAN_MONTH_NAMES, start=1)
}

_TIMEZONE_OFFSETS: Dict[str, timezone] = {
    "UTC": timezone.utc,
    "WIB": timezone(timedelta(hours=7)),
}

_TIMESTAMP_LINE_RE = re.compile(
    r"^(\d{2})\s+([A-Za-z]+)\s+(\d{4})\s*\|\s*(\d{2}):(\d{2})(?:\s+([A-Za-z0-9_+-]+))?$"
)

_ENTRY_LINE_RE = re.compile(
    r"^[▲▼]\s+(\d+)\.\s+([^\s|]+)\s*\|\s*([^|]+?)\s*\|\s*Harga:\s*(.+?)\s+USDT\s*\|\s*Volume 24J:\s*(.+?)\s+USDT$"
)

_PERCENT_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?%$")
_NUMBER_RE = re.compile(r"^(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?$")
_USDT_SYMBOL_RE = re.compile(r"^[A-Z0-9]+USDT$")


class ReportParseError(ValueError):
    """Raised when a legacy market report fails structural, numeric, or freshness checks."""

    def __init__(self, reason: str, detail: str = "") -> None:
        message = f"{reason}: {detail}" if detail else reason
        super().__init__(message)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class ParsedReportEntry:
    """One validated contract entry extracted from the legacy monitor report."""

    position: int
    symbol: str
    price_change_percent: Decimal
    report_price: Decimal
    quote_volume_usdt: Decimal


@dataclass(frozen=True)
class ParsedMarketReport:
    """Validated legacy market report with UTC timestamp and both 5-symbol groups."""

    report_time: datetime
    source_timezone_label: str
    strongest: Tuple[ParsedReportEntry, ...]
    weakest: Tuple[ParsedReportEntry, ...]


def _parse_decimal_number(raw: str, field_name: str) -> Decimal:
    text = raw.strip()
    if not _NUMBER_RE.fullmatch(text):
        raise ReportParseError(
            "malformed_number",
            f"invalid {field_name} format: {text!r}",
        )
    normalized = text.replace(",", "")
    try:
        value = Decimal(normalized)
    except InvalidOperation as exc:
        raise ReportParseError(
            "malformed_number",
            f"unparseable {field_name}: {text!r}",
        ) from exc
    if not value.is_finite():
        raise ReportParseError(
            "non_finite_number",
            f"non-finite {field_name}: {text!r}",
        )
    return value


def _parse_percentage(raw: str) -> Decimal:
    text = raw.strip()
    if not _PERCENT_RE.fullmatch(text):
        raise ReportParseError(
            "malformed_number",
            f"invalid percentage format: {text!r}",
        )
    try:
        value = Decimal(text[:-1])
    except InvalidOperation as exc:
        raise ReportParseError(
            "malformed_number",
            f"unparseable percentage: {text!r}",
        ) from exc
    if not value.is_finite():
        raise ReportParseError(
            "non_finite_number",
            f"non-finite percentage: {text!r}",
        )
    return value


def parse_report_timestamp(line: str) -> Tuple[datetime, str]:
    """Parse ``DD NamaBulan YYYY | HH:MM (UTC|WIB)`` into a UTC-aware datetime and label."""
    stripped = line.strip()
    match = _TIMESTAMP_LINE_RE.fullmatch(stripped)
    if match is None:
        raise ReportParseError(
            "invalid_report_timestamp",
            f"unrecognized timestamp format: {stripped!r}",
        )

    day_str, month_name, year_str, hour_str, minute_str, tz_label = match.groups()
    if not tz_label:
        raise ReportParseError(
            "missing_timezone",
            "report timestamp must include explicit UTC or WIB timezone",
        )
    if tz_label not in _TIMEZONE_OFFSETS:
        raise ReportParseError(
            "unsupported_timezone",
            f"unsupported timezone {tz_label!r}; expected UTC or WIB",
        )

    month = _MONTH_NAME_TO_NUMBER.get(month_name)
    if month is None:
        raise ReportParseError(
            "invalid_report_timestamp",
            f"unknown Indonesian month name: {month_name!r}",
        )

    try:
        local_dt = datetime(
            int(year_str),
            month,
            int(day_str),
            int(hour_str),
            int(minute_str),
            tzinfo=_TIMEZONE_OFFSETS[tz_label],
        )
    except ValueError as exc:
        raise ReportParseError(
            "invalid_report_timestamp",
            f"invalid calendar date/time in {stripped!r}",
        ) from exc

    return local_dt.astimezone(timezone.utc), tz_label


def validate_report_timestamp(
    report_time: datetime,
    received_time: datetime,
    max_report_age_minutes: int,
) -> None:
    """Reject reports older than ``max_report_age_minutes`` or >120s in the future."""
    if isinstance(max_report_age_minutes, bool) or not isinstance(max_report_age_minutes, int) or max_report_age_minutes <= 0:
        raise ReportParseError(
            "invalid_max_report_age",
            "max_report_age_minutes must be a positive integer",
        )
    if report_time.tzinfo is None or report_time.utcoffset() is None:
        raise ReportParseError(
            "invalid_report_timestamp",
            "report_time must be timezone-aware",
        )
    if received_time.tzinfo is None or received_time.utcoffset() is None:
        raise ReportParseError(
            "invalid_received_time",
            "received_time must be timezone-aware",
        )

    report_utc = report_time.astimezone(timezone.utc)
    received_utc = received_time.astimezone(timezone.utc)
    age_seconds = (received_utc - report_utc).total_seconds()

    if age_seconds < -MAX_FUTURE_SKEW_SECONDS:
        raise ReportParseError(
            "report_in_future",
            f"report_time is {-age_seconds:.1f}s ahead of received_time",
        )
    if age_seconds > max_report_age_minutes * 60:
        raise ReportParseError(
            "report_too_old",
            f"report_time is {age_seconds:.1f}s old (limit {max_report_age_minutes * 60}s)",
        )


def _parse_entry_line(line: str, seen_symbols: Set[str]) -> ParsedReportEntry:
    match = _ENTRY_LINE_RE.fullmatch(line)
    if match is None:
        raise ReportParseError(
            "malformed_entry_line",
            f"line does not match legacy report entry format: {line!r}",
        )

    pos_str, symbol, pct_raw, price_raw, volume_raw = match.groups()
    position = int(pos_str)
    if position <= 0:
        raise ReportParseError("invalid_position", f"position must be >= 1, got {position}")

    if not _USDT_SYMBOL_RE.fullmatch(symbol) or len(symbol) <= 4:
        raise ReportParseError(
            "invalid_symbol",
            f"symbol must be an uppercase USDT contract, got {symbol!r}",
        )
    if symbol in seen_symbols:
        raise ReportParseError(
            "duplicate_symbol",
            f"duplicate symbol {symbol!r} in report",
        )
    seen_symbols.add(symbol)

    price_change_percent = _parse_percentage(pct_raw)
    report_price = _parse_decimal_number(price_raw, "report_price")
    if report_price <= 0:
        raise ReportParseError(
            "non_positive_price",
            f"report_price must be positive for {symbol}, got {report_price}",
        )

    quote_volume_usdt = _parse_decimal_number(volume_raw, "quote_volume_usdt")
    if quote_volume_usdt < 0:
        raise ReportParseError(
            "negative_quote_volume",
            f"quote_volume_usdt must be non-negative for {symbol}, got {quote_volume_usdt}",
        )

    return ParsedReportEntry(
        position=position,
        symbol=symbol,
        price_change_percent=price_change_percent,
        report_price=report_price,
        quote_volume_usdt=quote_volume_usdt,
    )


def parse_market_report(
    text: str,
    *,
    max_report_age_minutes: int = 60,
    received_time: Optional[datetime] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> ParsedMarketReport:
    """Parse and validate a legacy Indonesian Binance Futures monitor report."""
    if not isinstance(text, str) or not text.strip():
        raise ReportParseError("empty_report", "report text must be a non-empty string")

    if received_time is None:
        clock = now_fn if now_fn is not None else lambda: datetime.now(timezone.utc)
        received_time = clock()

    lines = [line.strip() for line in text.splitlines()]

    title_indices = [
        idx for idx, line in enumerate(lines)
        if line == main.REPORT_TITLE or "LAPORAN PASAR FUTURES BINANCE" in line
    ]
    if len(title_indices) == 0:
        raise ReportParseError("missing_report_header", "legacy report title not found")
    if len(title_indices) > 1:
        raise ReportParseError("multiple_report_headers", "multiple report headers found")
    title_idx = title_indices[0]

    strongest_indices = [
        idx for idx, line in enumerate(lines) if line == main.REPORT_STRONGEST_HEADING
    ]
    if len(strongest_indices) == 0:
        raise ReportParseError("missing_strongest_section", "strongest section heading not found")
    if len(strongest_indices) > 1:
        raise ReportParseError("duplicate_strongest_section", "multiple strongest sections found")
    strongest_idx = strongest_indices[0]

    weakest_indices = [
        idx for idx, line in enumerate(lines) if line == main.REPORT_WEAKEST_HEADING
    ]
    if len(weakest_indices) == 0:
        raise ReportParseError("missing_weakest_section", "weakest section heading not found")
    if len(weakest_indices) > 1:
        raise ReportParseError("duplicate_weakest_section", "multiple weakest sections found")
    weakest_idx = weakest_indices[0]

    if not (title_idx < strongest_idx < weakest_idx):
        raise ReportParseError(
            "invalid_section_order",
            "report sections must appear in order: title, strongest, weakest",
        )

    timestamp_indices = [
        idx for idx, line in enumerate(lines) if _TIMESTAMP_LINE_RE.fullmatch(line) is not None
    ]
    if len(timestamp_indices) == 0:
        raise ReportParseError("missing_report_timestamp", "report timestamp line not found")
    if len(timestamp_indices) > 1:
        raise ReportParseError("multiple_report_timestamps", "multiple report timestamps found")
    ts_idx = timestamp_indices[0]
    if not (title_idx < ts_idx < strongest_idx):
        raise ReportParseError(
            "misplaced_report_timestamp",
            "report timestamp must appear between the title and strongest section",
        )

    report_time, source_tz_label = parse_report_timestamp(lines[ts_idx])
    validate_report_timestamp(report_time, received_time, max_report_age_minutes)

    seen_symbols: Set[str] = set()

    strongest_entries: List[ParsedReportEntry] = []
    for line in lines[strongest_idx + 1 : weakest_idx]:
        if not line:
            continue
        strongest_entries.append(_parse_entry_line(line, seen_symbols))

    if len(strongest_entries) != REQUIRED_ENTRIES_PER_GROUP:
        raise ReportParseError(
            "invalid_strongest_count",
            f"expected {REQUIRED_ENTRIES_PER_GROUP} strongest entries, got {len(strongest_entries)}",
        )

    weakest_entries: List[ParsedReportEntry] = []
    for line in lines[weakest_idx + 1 :]:
        if not line:
            continue
        if line.startswith("ℹ️") or line.startswith("Catatan:"):
            break
        weakest_entries.append(_parse_entry_line(line, seen_symbols))

    if len(weakest_entries) != REQUIRED_ENTRIES_PER_GROUP:
        raise ReportParseError(
            "invalid_weakest_count",
            f"expected {REQUIRED_ENTRIES_PER_GROUP} weakest entries, got {len(weakest_entries)}",
        )

    return ParsedMarketReport(
        report_time=report_time,
        source_timezone_label=source_tz_label,
        strongest=tuple(strongest_entries),
        weakest=tuple(weakest_entries),
    )

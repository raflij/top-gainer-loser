"""Plain-text Indonesian Telegram report builder for verified scalping signals and status notices."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re
from typing import List, Optional, Sequence, Tuple

import main
from analyzer.analysis_validator import ValidatedCandidate
from analyzer.market_data import CandidateVerificationResult
from analyzer.settings import AnalyzerSecretRedactor, AnalyzerSettings

WIB_TIMEZONE = timezone(timedelta(hours=7))
TELEGRAM_MAX_CHARS = main.TELEGRAM_MAX_CHARS

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")

# Visual vocabulary of the report. One constant per semantic role keeps the
# rendered message consistent and lets the whole layout change in one place.
_ICON_BRAND = "⚡"
_ICON_LONG = "🟢"
_ICON_SHORT = "🔴"
_ICON_OK = "✅"
_ICON_FAIL = "❌"
_ICON_WARN = "⚠️"
_ICON_INFO = "ℹ️"
_ICON_CALENDAR = "🗓"
_ICON_TIMER = "⏱"
_ICON_LAUNCH = "🚀"
_ICON_HOURGLASS = "⏳"
_ICON_LOCK = "🔒"
_ICON_CLOCK = "🕒"
_ICON_CONFIDENCE = "📊"
_ICON_PRICE = "💵"
_ICON_TREND = "📈"
_ICON_VOLUME = "💰"
_ICON_ENTRY = "🎯"
_ICON_STOP_LOSS = "🛑"
_ICON_TAKE_PROFIT = "🏁"
_ICON_REASON = "💡"
_ICON_CALC = "🧮"
_ICON_DOCUMENT = "📄"

_SEPARATOR = "─" * 30
_BULLET = "•"
_MIDDLE_DOT = " · "


@dataclass(frozen=True)
class BuiltTelegramReport:
    """Rendered plain-text Telegram message(s) and issuance metadata."""

    messages: Tuple[str, ...]
    issuance_time: datetime
    expiry_time: datetime
    is_partial: bool


def _require_utc_datetime(value: datetime, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{field_name} harus berupa datetime timezone-aware.")
    return value.astimezone(timezone.utc)


def to_wib(moment: datetime) -> datetime:
    """Convert a timezone-aware datetime to Asia/Jakarta (WIB, UTC+7)."""
    utc_dt = _require_utc_datetime(moment, "moment")
    return utc_dt.astimezone(WIB_TIMEZONE)


def format_wib_date(moment: datetime) -> str:
    """Format a datetime as ``DD NamaBulan YYYY`` in WIB."""
    wib = to_wib(moment)
    month_name = main.INDONESIAN_MONTH_NAMES[wib.month - 1]
    return f"{wib.day:02d} {month_name} {wib.year:04d}"


def format_wib_time(moment: datetime, *, include_seconds: bool = True) -> str:
    """Format a datetime's clock time in WIB."""
    wib = to_wib(moment)
    if include_seconds:
        return f"{wib.hour:02d}:{wib.minute:02d}:{wib.second:02d} WIB"
    return f"{wib.hour:02d}:{wib.minute:02d} WIB"


def format_wib_datetime(moment: datetime, *, include_seconds: bool = True) -> str:
    """Format a datetime as ``DD NamaBulan YYYY | HH:MM(:SS) WIB``."""
    return f"{format_wib_date(moment)} | {format_wib_time(moment, include_seconds=include_seconds)}"


def sanitize_dynamic_text(
    text: str,
    *,
    redactor: Optional[AnalyzerSecretRedactor] = None,
    max_len: Optional[int] = None,
) -> str:
    """Redact secrets, strip control characters, collapse whitespace, and bound length."""
    cleaned = str(text)
    if redactor is not None:
        cleaned = redactor.redact(cleaned)
    else:
        cleaned = AnalyzerSecretRedactor().redact(cleaned)
    cleaned = _CONTROL_CHARS_RE.sub(" ", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if max_len is not None and max_len > 0 and len(cleaned) > max_len:
        if max_len <= 3:
            return cleaned[:max_len]
        return cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def _format_allocation_pct(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text}%"


def _format_rr(rr: Decimal) -> str:
    rounded = main._quantize(rr, Decimal("0.01"))
    return f"1:{format(rounded, 'f')}"


def _format_compact_volume(value: Decimal) -> str:
    """Render a traded value as a compact magnitude, e.g. 1.579B or 155.62M.

    The report template keeps volume to one line alongside the change, so the
    full thousands-separated number is replaced by a short B/M/K suffix with
    up to two decimals. A value below 1,000 is shown as-is.
    """
    for suffix, divisor in (("B", Decimal("1e9")), ("M", Decimal("1e6")), ("K", Decimal("1e3"))):
        if value >= divisor:
            scaled = main._quantize(value / divisor, Decimal("0.01"))
            text = format(scaled, "f")
            if "." in text:
                text = text.rstrip("0").rstrip(".")
            return f"{text}{suffix}"
    text = format(main._quantize(value, Decimal("0.01")), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _render_header(
    *,
    settings: AnalyzerSettings,
    report_time: datetime,
    analysis_time: datetime,
    issuance_time: datetime,
    expiry_time: datetime,
    has_long: bool,
    has_short: bool,
) -> str:
    alloc_pct_text = _format_allocation_pct(settings.position_margin_allocation_pct)
    date_text = format_wib_date(report_time)
    time_text = format_wib_time(report_time, include_seconds=False)
    ref_line = (
        f"{date_text} · {time_text} | "
        f"{settings.margin_mode_reference} {settings.leverage_reference}x | "
        f"Ref. alokasi {alloc_pct_text}"
    )
    lines = [
        f"{_ICON_BRAND} *SCALPING USDⓈ-M*",
        ref_line,
    ]
    return "\n".join(lines)


def _render_candidate_block(
    *,
    direction_label: str,
    candidate: ValidatedCandidate,
    verification_status: str,
    analysis_time: datetime,
    redactor: Optional[AnalyzerSecretRedactor],
    reason_max_chars: int,
) -> str:
    tick_size = candidate.snapshot.filters.tick_size
    last_price_str = main.format_price(candidate.snapshot.last_price, tick_size)
    change_str = main.format_percentage(candidate.snapshot.price_change_percent)
    volume_str = _format_compact_volume(candidate.snapshot.quote_volume_24h)

    direction_icon = _ICON_LONG if direction_label == "LONG" else _ICON_SHORT
    symbol_header = (
        f"{direction_icon} *{candidate.symbol} {direction_label}* · "
        f"*{candidate.confidence}* (kualitatif, tidak terkalibrasi)"
    )
    price_line = f"`{last_price_str}` ({change_str}) · Vol `{volume_str}`"

    entry1_price = main.format_price(candidate.entry_1.price, tick_size)
    rr1 = _format_rr(candidate.entry_1.gross_rr)
    if candidate.entry_2 is not None:
        entry2_price = main.format_price(candidate.entry_2.price, tick_size)
        rr2 = _format_rr(candidate.entry_2.gross_rr)
        entry_line = f"Entry: `{entry1_price}` / `{entry2_price}`"
        rr_line = f"R:R: `{rr1}` / `{rr2}`"
    else:
        entry_line = f"Entry: `{entry1_price}`"
        rr_line = f"R:R: `{rr1}`"

    stop_line = f"SL: `{main.format_price(candidate.stop_loss, tick_size)}`"
    tp_values = [main.format_price(tp, tick_size) for tp in candidate.take_profits]
    tp_line = "TP: " + " / ".join(f"`{v}`" for v in tp_values)

    reason_lines: List[str] = []
    for raw_reason in candidate.reasons:
        safe_reason = sanitize_dynamic_text(
            raw_reason,
            redactor=redactor,
            max_len=reason_max_chars,
        )
        if safe_reason:
            reason_lines.append(safe_reason)
    joined_reason = "; ".join(reason_lines)
    reason_line = f"{_ICON_REASON} {joined_reason}" if joined_reason else ""

    lines = [
        symbol_header,
        price_line,
        entry_line,
        stop_line,
        tp_line,
        rr_line,
    ]
    if reason_line:
        lines.append(reason_line)
    lines.append(f"{_ICON_OK} Validasi data: {verification_status}")

    for warning in candidate.warnings:
        safe_warning = sanitize_dynamic_text(
            warning,
            redactor=redactor,
            max_len=reason_max_chars,
        )
        if safe_warning:
            lines.append(f"{_ICON_WARN} Peringatan: {safe_warning}")

    return "\n".join(lines)


def _render_unavailable_block(
    *,
    direction_label: str,
    reason: Optional[str],
    redactor: Optional[AnalyzerSecretRedactor],
    reason_max_chars: int,
) -> str:
    safe_reason = sanitize_dynamic_text(
        reason or "Tidak memenuhi kriteria validasi atau verifikasi.",
        redactor=redactor,
        max_len=reason_max_chars,
    )
    direction_icon = _ICON_LONG if direction_label == "LONG" else _ICON_SHORT
    return "\n".join(
        [
            f"{direction_icon} {direction_label} — TIDAK TERSEDIA",
            f"{_ICON_INFO} Alasan: {safe_reason}",
        ]
    )


def _resolve_verified_side(
    candidate: Optional[ValidatedCandidate],
    verification: Optional[CandidateVerificationResult],
    unavailable_reason: Optional[str],
) -> Tuple[Optional[ValidatedCandidate], str, Optional[str]]:
    if candidate is None:
        return None, "", unavailable_reason or "Kandidat tidak tersedia."
    if verification is not None and not verification.passed:
        reason = verification.invalid_reason or unavailable_reason or "Gagal verifikasi pasca-analisis."
        return None, "", reason
    status_label = verification.status_label if verification is not None else "LOLOS"
    return candidate, status_label, None


def build_signal_report(
    *,
    settings: AnalyzerSettings,
    report_time: datetime,
    analysis_time: datetime,
    issuance_time: datetime,
    long_candidate: Optional[ValidatedCandidate],
    short_candidate: Optional[ValidatedCandidate],
    long_verification: Optional[CandidateVerificationResult] = None,
    short_verification: Optional[CandidateVerificationResult] = None,
    long_unavailable_reason: Optional[str] = None,
    short_unavailable_reason: Optional[str] = None,
    redactor: Optional[AnalyzerSecretRedactor] = None,
) -> BuiltTelegramReport:
    """Build plain-text Indonesian signal report (1 or 2 messages, each <= 4096 chars)."""
    report_utc = _require_utc_datetime(report_time, "report_time")
    analysis_utc = _require_utc_datetime(analysis_time, "analysis_time")
    issuance_utc = _require_utc_datetime(issuance_time, "issuance_time")
    expiry_utc = issuance_utc + timedelta(minutes=settings.signal_validity_minutes)

    resolved_long, long_status, long_reason = _resolve_verified_side(
        long_candidate, long_verification, long_unavailable_reason
    )
    resolved_short, short_status, short_reason = _resolve_verified_side(
        short_candidate, short_verification, short_unavailable_reason
    )

    if resolved_long is None and resolved_short is None:
        raise ValueError(
            "Tidak ada kandidat terverifikasi; gunakan build_failure_report untuk laporan gagal."
        )

    header = _render_header(
        settings=settings,
        report_time=report_utc,
        analysis_time=analysis_utc,
        issuance_time=issuance_utc,
        expiry_time=expiry_utc,
        has_long=resolved_long is not None,
        has_short=resolved_short is not None,
    )
    footer = f"{_ICON_TIMER} Valid sampai: {format_wib_time(expiry_utc, include_seconds=True)}"

    def _build_parts(reason_max_chars: int) -> Tuple[str, str]:
        if resolved_long is not None:
            long_block = _render_candidate_block(
                direction_label="LONG",
                candidate=resolved_long,
                verification_status=long_status,
                analysis_time=analysis_utc,
                redactor=redactor,
                reason_max_chars=reason_max_chars,
            )
        else:
            long_block = _render_unavailable_block(
                direction_label="LONG",
                reason=long_reason,
                redactor=redactor,
                reason_max_chars=reason_max_chars,
            )

        if resolved_short is not None:
            short_block = _render_candidate_block(
                direction_label="SHORT",
                candidate=resolved_short,
                verification_status=short_status,
                analysis_time=analysis_utc,
                redactor=redactor,
                reason_max_chars=reason_max_chars,
            )
        else:
            short_block = _render_unavailable_block(
                direction_label="SHORT",
                reason=short_reason,
                redactor=redactor,
                reason_max_chars=reason_max_chars,
            )
        return long_block, short_block

    for reason_budget in (240, 120, 60):
        long_block, short_block = _build_parts(reason_budget)
        single = "\n\n".join([header, long_block, short_block, footer])
        if len(single) <= TELEGRAM_MAX_CHARS:
            return BuiltTelegramReport(
                messages=(single,),
                issuance_time=issuance_utc,
                expiry_time=expiry_utc,
                is_partial=(resolved_long is None or resolved_short is None),
            )

    # Split deterministically at the SHORT candidate boundary into at most 2 messages.
    for reason_budget in (240, 120, 60, 30):
        long_block, short_block = _build_parts(reason_budget)
        part1 = "\n\n".join([header, long_block])
        part2 = "\n\n".join([short_block, footer])
        if len(part1) <= TELEGRAM_MAX_CHARS and len(part2) <= TELEGRAM_MAX_CHARS:
            return BuiltTelegramReport(
                messages=(part1, part2),
                issuance_time=issuance_utc,
                expiry_time=expiry_utc,
                is_partial=(resolved_long is None or resolved_short is None),
            )

    # Final hard-cap safeguard so Telegram 4096-char limit is never violated.
    long_block, short_block = _build_parts(20)
    part1 = "\n\n".join([header, long_block])[:TELEGRAM_MAX_CHARS]
    part2 = "\n\n".join([short_block, footer])[:TELEGRAM_MAX_CHARS]
    return BuiltTelegramReport(
        messages=(part1, part2),
        issuance_time=issuance_utc,
        expiry_time=expiry_utc,
        is_partial=(resolved_long is None or resolved_short is None),
    )


def build_progress_notice(stage: str) -> str:
    """Build the short acknowledgement sent while the analysis is still running."""
    return "\n".join(
        [
            f"{_ICON_HOURGLASS} Menganalisis laporan…",
            f"{_ICON_INFO} Tahap: {stage}",
        ]
    )


def build_failure_report(
    *,
    reason: str,
    failure_time: datetime,
    report_time: Optional[datetime] = None,
    long_unavailable_reason: Optional[str] = None,
    short_unavailable_reason: Optional[str] = None,
    redactor: Optional[AnalyzerSecretRedactor] = None,
) -> Tuple[str, ...]:
    """Build a sanitized plain-text Indonesian status/failure message (<= 4096 chars)."""
    failure_utc = _require_utc_datetime(failure_time, "failure_time")
    safe_reason = sanitize_dynamic_text(
        reason or "Analisis gagal diselesaikan.",
        redactor=redactor,
        max_len=400,
    )

    lines = [
        f"{_ICON_WARN} SCALPING FUTURES USDⓈ-M — TIDAK DAPAT DIPROSES",
        f"{_ICON_FAIL} TIDAK ADA SINYAL DITERBITKAN",
        (
            f"{_ICON_CLOCK} Status: "
            f"{format_wib_datetime(failure_utc, include_seconds=True)}"
        ),
    ]
    if report_time is not None:
        report_utc = _require_utc_datetime(report_time, "report_time")
        lines.append(
            f"{_ICON_CALENDAR} Laporan acuan: "
            f"{format_wib_datetime(report_utc, include_seconds=False)}"
        )
    lines.append(f"{_ICON_INFO} Alasan: {safe_reason}")

    if long_unavailable_reason:
        safe_long = sanitize_dynamic_text(
            long_unavailable_reason,
            redactor=redactor,
            max_len=300,
        )
        lines.append(f"{_ICON_LONG} LONG — TIDAK TERSEDIA: {safe_long}")
    if short_unavailable_reason:
        safe_short = sanitize_dynamic_text(
            short_unavailable_reason,
            redactor=redactor,
            max_len=300,
        )
        lines.append(f"{_ICON_SHORT} SHORT — TIDAK TERSEDIA: {safe_short}")

    lines.extend(
        [
            _SEPARATOR,
            f"{_ICON_LOCK} Sistem read-only; tidak ada order yang dipasang dan tidak ada sinyal aktif yang berlaku.",
        ]
    )

    message = "\n".join(lines)
    if len(message) > TELEGRAM_MAX_CHARS:
        message = message[: TELEGRAM_MAX_CHARS - 3].rstrip() + "..."
    return (message,)

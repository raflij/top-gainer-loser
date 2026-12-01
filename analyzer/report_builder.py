"""Plain-text Indonesian Telegram report builder for verified scalping signals and status notices."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re
from typing import List, Optional, Sequence, Tuple

import main
from analyzer.analysis_validator import EntryEvaluation, ValidatedCandidate
from analyzer.market_data import CandidateVerificationResult
from analyzer.settings import AnalyzerSecretRedactor, AnalyzerSettings

WIB_TIMEZONE = timezone(timedelta(hours=7))
TELEGRAM_MAX_CHARS = main.TELEGRAM_MAX_CHARS

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")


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


def _resolve_candidate_data_timestamp(
    candidate: ValidatedCandidate,
    fallback_time: datetime,
) -> datetime:
    if candidate.snapshot.traces:
        return max(trace.request_ended_utc for trace in candidate.snapshot.traces)
    return fallback_time


def _format_entry_qty_flags(entry: EntryEvaluation) -> str:
    flags: List[str] = []
    if entry.min_qty_ok is False:
        flags.append("di bawah minQty")
    if entry.max_qty_ok is False:
        flags.append("melebihi maxQty")
    if entry.min_notional_ok is False:
        flags.append("di bawah MIN_NOTIONAL")
    if not flags:
        return ""
    return f" [PERINGATAN: {', '.join(flags)}]"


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
    if has_long and has_short:
        status_line = "Status Sinyal: LENGKAP (LONG & SHORT)"
    elif has_long:
        status_line = "Status Sinyal: PARSIAL (Hanya LONG tersedia; SHORT tidak tersedia)"
    else:
        status_line = "Status Sinyal: PARSIAL (Hanya SHORT tersedia; LONG tidak tersedia)"

    alloc_pct_text = _format_allocation_pct(settings.position_margin_allocation_pct)
    lines = [
        "ANALISIS SCALPING FUTURES (USDⓈ-M)",
        status_line,
        f"Tanggal Laporan: {format_wib_date(report_time)}",
        f"Waktu Laporan: {format_wib_time(report_time, include_seconds=False)}",
        f"Waktu Analisis: {format_wib_datetime(analysis_time, include_seconds=True)}",
        f"Waktu Penerbitan: {format_wib_datetime(issuance_time, include_seconds=True)}",
        (
            f"Berlaku Hingga: {format_wib_datetime(expiry_time, include_seconds=True)} "
            f"({settings.signal_validity_minutes} menit)"
        ),
        (
            f"Mode acuan: {settings.margin_mode_reference} | "
            f"Leverage acuan: {settings.leverage_reference}x | "
            f"Alokasi margin acuan: {alloc_pct_text}"
        ),
        (
            "Catatan Acuan: Mode, leverage, dan alokasi margin di atas hanya acuan "
            "pelaporan, bukan pengaturan akun Binance."
        ),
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
    step_size = candidate.snapshot.filters.step_size
    data_ts = _resolve_candidate_data_timestamp(candidate, analysis_time)

    last_price_str = main.format_price(candidate.snapshot.last_price, tick_size)
    change_str = main.format_percentage(candidate.snapshot.price_change_percent)
    volume_str = main.format_quote_volume(candidate.snapshot.quote_volume_24h)

    entry1_price_str = main.format_price(candidate.entry_1.price, tick_size)
    entry1_line = (
        f"Entry 1: {entry1_price_str} | "
        f"R:R Kotor (TP1): {_format_rr(candidate.entry_1.gross_rr)} "
        f"({candidate.entry_1.rr_status})"
    )

    if candidate.entry_2 is not None:
        entry2_price_str = main.format_price(candidate.entry_2.price, tick_size)
        entry2_line = (
            f"Entry 2: {entry2_price_str} | "
            f"R:R Kotor (TP1): {_format_rr(candidate.entry_2.gross_rr)} "
            f"({candidate.entry_2.rr_status})"
        )
    else:
        entry2_line = "Entry 2: TIDAK ADA"

    sl_str = main.format_price(candidate.stop_loss, tick_size)
    tp_parts = [
        f"TP{idx} {main.format_price(tp, tick_size)}"
        for idx, tp in enumerate(candidate.take_profits, start=1)
    ]

    lines = [
        f"[{direction_label}] {candidate.symbol}",
        f"Penilaian AI: {candidate.confidence} (kualitatif, tidak terkalibrasi)",
        f"Harga Terakhir (Analisis): {last_price_str} USDT",
        f"Perubahan 24J: {change_str} | Volume 24J: {volume_str} USDT",
        f"Waktu Data: {format_wib_datetime(data_ts, include_seconds=True)}",
        f"Verifikasi Sentuhan & Kesegaran: {verification_status}",
        entry1_line,
        entry2_line,
        f"Stop Loss: {sl_str} (MARK_PRICE)",
        f"Take Profit: {' | '.join(tp_parts)}",
        "Alasan AI:",
    ]

    for raw_reason in candidate.reasons:
        safe_reason = sanitize_dynamic_text(
            raw_reason,
            redactor=redactor,
            max_len=reason_max_chars,
        )
        if safe_reason:
            lines.append(f"- {safe_reason}")

    if candidate.allocation is not None:
        alloc = candidate.allocation
        alloc_pct_str = _format_allocation_pct(alloc.allocation_pct)
        ref_margin_str = main.format_quote_volume(alloc.reference_margin_total_usdt)
        ind_margin_str = main.format_quote_volume(alloc.indicative_margin_usdt)
        ind_notional_str = main.format_quote_volume(alloc.indicative_notional_usdt)

        lines.append("Simulasi Alokasi (Estimasi):")
        lines.append(
            f"- Margin Indikatif ({alloc_pct_str} dari {ref_margin_str} USDT): "
            f"{ind_margin_str} USDT"
        )
        lines.append(
            f"- Notional Indikatif ({alloc.leverage_reference}x): {ind_notional_str} USDT"
        )

        if (
            candidate.entry_1.estimated_qty is not None
            and candidate.entry_1.notional_usdt is not None
        ):
            qty1_str = main.format_price(candidate.entry_1.estimated_qty, step_size)
            notional1_str = main.format_quote_volume(candidate.entry_1.notional_usdt)
            flags1 = _format_entry_qty_flags(candidate.entry_1)
            lines.append(
                f"- Estimasi Qty Entry 1: {qty1_str} (Notional: {notional1_str} USDT){flags1}"
            )

        if (
            candidate.entry_2 is not None
            and candidate.entry_2.estimated_qty is not None
            and candidate.entry_2.notional_usdt is not None
        ):
            qty2_str = main.format_price(candidate.entry_2.estimated_qty, step_size)
            notional2_str = main.format_quote_volume(candidate.entry_2.notional_usdt)
            flags2 = _format_entry_qty_flags(candidate.entry_2)
            lines.append(
                f"- Estimasi Qty Entry 2: {qty2_str} (Notional: {notional2_str} USDT){flags2}"
            )

        if alloc.simulated_avg_entry is not None:
            avg_entry_str = main.format_price(alloc.simulated_avg_entry, tick_size)
            lines.append(f"- Rata-rata Entry Tertimbang (Simulasi): {avg_entry_str} USDT")

        if alloc.combined_gross_rr is not None and alloc.combined_rr_status is not None:
            lines.append(
                f"- R:R Kotor Gabungan (TP1): {_format_rr(alloc.combined_gross_rr)} "
                f"({alloc.combined_rr_status})"
            )
    else:
        lines.append("Simulasi nominal: TIDAK DIKONFIGURASI")

    if candidate.warnings:
        for warning in candidate.warnings:
            safe_warning = sanitize_dynamic_text(
                warning,
                redactor=redactor,
                max_len=reason_max_chars,
            )
            if safe_warning:
                lines.append(f"Peringatan: {safe_warning}")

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
    return "\n".join(
        [
            f"[{direction_label}] — TIDAK TERSEDIA",
            f"Alasan: {safe_reason}",
        ]
    )


def _render_risk_disclosure() -> str:
    return "\n".join(
        [
            "Pengungkapan Risiko (CROSS):",
            "- Cross Margin menggunakan saldo margin bersama; pergerakan harga berlawanan berisiko terhadap seluruh saldo margin terkait.",
            "- Acuan alokasi 1-2% adalah margin awal referensi, bukan batas kerugian maksimum (max-loss cap).",
            "- Seluruh estimasi R:R dan alokasi belum memperhitungkan fee transaksi, funding rate, dan slippage.",
            "- Sentuhan harga pada data trade historis tidak menjamin order akan terisi (fill).",
            "- Sistem bersifat read-only dan tidak memiliki visibilitas saldo, posisi terbuka, atau margin akun Binance Anda.",
            "- Eksekusi order dan manajemen risiko sepenuhnya dilakukan secara manual oleh pengguna.",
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
    risk_block = _render_risk_disclosure()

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
        single = "\n\n".join([header, long_block, short_block, risk_block])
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
        part2 = "\n\n".join([short_block, risk_block])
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
    part2 = "\n\n".join([short_block, risk_block])[:TELEGRAM_MAX_CHARS]
    return BuiltTelegramReport(
        messages=(part1, part2),
        issuance_time=issuance_utc,
        expiry_time=expiry_utc,
        is_partial=(resolved_long is None or resolved_short is None),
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
        "STATUS ANALISIS SCALPING FUTURES (USDⓈ-M)",
        "Status: TIDAK ADA SINYAL DITERBITKAN",
        f"Waktu Status: {format_wib_datetime(failure_utc, include_seconds=True)}",
    ]
    if report_time is not None:
        report_utc = _require_utc_datetime(report_time, "report_time")
        lines.append(
            f"Waktu Laporan Acuan: {format_wib_datetime(report_utc, include_seconds=False)}"
        )
    lines.append(f"Alasan: {safe_reason}")

    if long_unavailable_reason:
        safe_long = sanitize_dynamic_text(
            long_unavailable_reason,
            redactor=redactor,
            max_len=300,
        )
        lines.append(f"[LONG] — TIDAK TERSEDIA: {safe_long}")
    if short_unavailable_reason:
        safe_short = sanitize_dynamic_text(
            short_unavailable_reason,
            redactor=redactor,
            max_len=300,
        )
        lines.append(f"[SHORT] — TIDAK TERSEDIA: {safe_short}")

    lines.append(
        "Catatan: Sistem read-only; tidak ada order yang dipasang dan tidak ada sinyal aktif yang berlaku."
    )

    message = "\n".join(lines)
    if len(message) > TELEGRAM_MAX_CHARS:
        message = message[: TELEGRAM_MAX_CHARS - 3].rstrip() + "..."
    return (message,)

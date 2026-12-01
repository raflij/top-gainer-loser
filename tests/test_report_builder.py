"""Unit tests for analyzer.report_builder."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from analyzer.analysis_validator import (
    AllocationSimulation,
    EntryEvaluation,
    RR_STATUS_BELOW_TARGET,
    RR_STATUS_MET,
    ValidatedCandidate,
)
from analyzer.market_data import (
    CandidateVerificationResult,
    EndpointTrace,
    SymbolFilters,
    SymbolMarketSnapshot,
)
from analyzer.report_builder import (
    TELEGRAM_MAX_CHARS,
    build_failure_report,
    build_signal_report,
)
from analyzer.settings import AnalyzerSecretRedactor, AnalyzerSettings


def _make_settings(
    *,
    reference_margin_total_usdt: Decimal | None = Decimal("1000"),
    allocation_pct: Decimal = Decimal("1.5"),
    signal_validity_minutes: int = 5,
) -> AnalyzerSettings:
    return AnalyzerSettings(
        telegram_allowed_user_ids=(123456,),
        max_report_age_minutes=60,
        signal_validity_minutes=signal_validity_minutes,
        analysis_deadline_seconds=90,
        market_data_timeout_seconds=25,
        market_data_max_snapshot_seconds=15,
        kline_limit_per_interval=30,
        depth_limit_selected_symbols=20,
        sl_reference_price_type="MARK_PRICE",
        leverage_reference=20,
        margin_mode_reference="CROSS",
        ai_max_calls_per_analysis=2,
        ai_messages_url="https://api.anthropic.com/v1/messages",
        ai_model="claude-sonnet-4-5",
        ai_api_version="2023-06-01",
        ai_auth_mode="x-api-key",
        ai_max_tokens=4096,
        ai_timeout_seconds=30,
        ai_structured_output_supported=False,
        position_margin_allocation_pct=allocation_pct,
        target_rr=Decimal("1.5"),
        entry_allocation_split={"entry_1": Decimal("50"), "entry_2": Decimal("50")},
        reference_margin_total_usdt=reference_margin_total_usdt,
    )


def _make_snapshot(
    symbol: str,
    *,
    last_price: Decimal,
    change_pct: Decimal,
    quote_volume: Decimal,
    tick_size: Decimal = Decimal("0.01"),
    step_size: Decimal = Decimal("0.01"),
    trace_time: datetime | None = None,
) -> SymbolMarketSnapshot:
    ts = trace_time or datetime(2026, 12, 1, 10, 5, 12, tzinfo=timezone.utc)
    return SymbolMarketSnapshot(
        symbol=symbol,
        filters=SymbolFilters(
            symbol=symbol,
            tick_size=tick_size,
            step_size=step_size,
            min_qty=Decimal("0.01"),
            max_qty=Decimal("10000"),
            min_notional=Decimal("5"),
        ),
        last_price=last_price,
        price_change_percent=change_pct,
        quote_volume_24h=quote_volume,
        mark_price=last_price,
        funding_rate=Decimal("0.0001"),
        best_bid_price=last_price - tick_size,
        best_bid_qty=Decimal("10"),
        best_ask_price=last_price + tick_size,
        best_ask_qty=Decimal("10"),
        klines={},
        traces=(
            EndpointTrace(
                endpoint="/fapi/v1/ticker/24hr",
                symbol=symbol,
                request_started_utc=ts,
                request_ended_utc=ts,
                received_monotonic=100.0,
                exchange_time_ms=None,
            ),
        ),
    )


def _make_candidate(
    *,
    direction: str,
    symbol: str,
    with_entry_2: bool = True,
    with_allocation: bool = True,
    reasons: tuple[str, ...] = ("Momentum kuat di atas EMA", "Volume 24J meningkat"),
    warnings: tuple[str, ...] = (),
    min_qty_ok: bool = True,
) -> ValidatedCandidate:
    if direction == "long":
        last_price = Decimal("100.00")
        e1_price = Decimal("99.50")
        e2_price = Decimal("99.00")
        sl = Decimal("98.00")
        tps = (Decimal("102.00"), Decimal("103.50"))
        change_pct = Decimal("12.34")
    else:
        last_price = Decimal("50.00")
        e1_price = Decimal("50.50")
        e2_price = Decimal("51.00")
        sl = Decimal("52.00")
        tps = (Decimal("48.00"), Decimal("47.00"), Decimal("46.00"))
        change_pct = Decimal("-8.50")

    snap = _make_snapshot(
        symbol,
        last_price=last_price,
        change_pct=change_pct,
        quote_volume=Decimal("123456789.12"),
    )

    entry_1 = EntryEvaluation(
        label="entry_1",
        price=e1_price,
        gross_rr=Decimal("1.67"),
        rr_status=RR_STATUS_MET,
        notional_usdt=Decimal("150.00") if with_allocation else None,
        estimated_qty=Decimal("1.50") if with_allocation else None,
        actual_notional_usdt=Decimal("149.25") if with_allocation else None,
        min_qty_ok=min_qty_ok if with_allocation else None,
        max_qty_ok=True if with_allocation else None,
        min_notional_ok=True if with_allocation else None,
    )
    entry_2 = (
        EntryEvaluation(
            label="entry_2",
            price=e2_price,
            gross_rr=Decimal("3.00"),
            rr_status=RR_STATUS_MET,
            notional_usdt=Decimal("150.00") if with_allocation else None,
            estimated_qty=Decimal("1.51") if with_allocation else None,
            actual_notional_usdt=Decimal("149.49") if with_allocation else None,
            min_qty_ok=True if with_allocation else None,
            max_qty_ok=True if with_allocation else None,
            min_notional_ok=True if with_allocation else None,
        )
        if with_entry_2
        else None
    )
    allocation = (
        AllocationSimulation(
            reference_margin_total_usdt=Decimal("1000.00"),
            allocation_pct=Decimal("1.5"),
            leverage_reference=20,
            indicative_margin_usdt=Decimal("15.00"),
            indicative_notional_usdt=Decimal("300.00"),
            simulated_avg_entry=Decimal("99.25") if direction == "long" else Decimal("50.75"),
            combined_gross_rr=Decimal("2.20"),
            combined_rr_status=RR_STATUS_MET,
        )
        if with_allocation
        else None
    )

    return ValidatedCandidate(
        direction=direction,
        symbol=symbol,
        confidence="TINGGI",
        entry_1=entry_1,
        entry_2=entry_2,
        stop_loss=sl,
        take_profits=tps,
        reasons=reasons,
        snapshot=snap,
        allocation=allocation,
        warnings=warnings,
    )


def _make_verification(direction: str, symbol: str, passed: bool = True, reason: str | None = None) -> CandidateVerificationResult:
    return CandidateVerificationResult(
        direction=direction,
        symbol=symbol,
        passed=passed,
        touch_verification_complete=passed,
        status_label="LOLOS" if passed else "GAGAL",
        invalid_reason=reason,
        final_snapshot=None,
        agg_trades_count=10,
        agg_trades_pages_fetched=1,
        mark_price_candles_count=1,
        verification_time_ms=1796119515000,
        traces=(),
    )


class ReportBuilderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.report_time = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
        self.analysis_time = datetime(2026, 12, 1, 10, 5, 12, tzinfo=timezone.utc)
        self.issuance_time = datetime(2026, 12, 1, 10, 5, 45, tzinfo=timezone.utc)

    def test_wib_conversion_and_issuance_derived_expiry(self) -> None:
        settings = _make_settings(signal_validity_minutes=5)
        long_c = _make_candidate(direction="long", symbol="SOLUSDT", with_entry_2=True)
        short_c = _make_candidate(direction="short", symbol="DOGEUSDT", with_entry_2=True)

        built = build_signal_report(
            settings=settings,
            report_time=self.report_time,
            analysis_time=self.analysis_time,
            issuance_time=self.issuance_time,
            long_candidate=long_c,
            short_candidate=short_c,
            long_verification=_make_verification("long", "SOLUSDT"),
            short_verification=_make_verification("short", "DOGEUSDT"),
        )

        self.assertFalse(built.is_partial)
        self.assertEqual(built.expiry_time, self.issuance_time + timedelta(minutes=5))
        self.assertEqual(len(built.messages), 1)
        text = built.messages[0]

        # UTC 10:00 -> 17:00 WIB; UTC 10:05:45 -> 17:05:45 WIB; expiry -> 17:10:45 WIB
        self.assertIn("Tanggal Laporan: 01 Desember 2026", text)
        self.assertIn("Waktu Laporan: 17:00 WIB", text)
        self.assertIn("Waktu Analisis: 01 Desember 2026 | 17:05:12 WIB", text)
        self.assertIn("Waktu Penerbitan: 01 Desember 2026 | 17:05:45 WIB", text)
        self.assertIn("Berlaku Hingga: 01 Desember 2026 | 17:10:45 WIB (5 menit)", text)
        self.assertIn("Mode acuan: CROSS | Leverage acuan: 20x | Alokasi margin acuan: 1.5%", text)
        self.assertIn("bukan pengaturan akun Binance", text)
        self.assertIn("(kualitatif, tidak terkalibrasi)", text)
        self.assertIn("Verifikasi Sentuhan & Kesegaran: LOLOS", text)
        self.assertIn("Status Sinyal: LENGKAP (LONG & SHORT)", text)

    def test_one_entry_formatting_has_no_dangling_dash_or_status(self) -> None:
        settings = _make_settings()
        long_c = _make_candidate(direction="long", symbol="SOLUSDT", with_entry_2=False)
        short_c = _make_candidate(direction="short", symbol="DOGEUSDT", with_entry_2=True)

        built = build_signal_report(
            settings=settings,
            report_time=self.report_time,
            analysis_time=self.analysis_time,
            issuance_time=self.issuance_time,
            long_candidate=long_c,
            short_candidate=short_c,
        )
        text = built.messages[0]
        self.assertIn("Entry 2: TIDAK ADA\n", text)
        self.assertNotIn("Entry 2: TIDAK ADA |", text)
        self.assertNotIn("Entry 2: TIDAK ADA —", text)
        self.assertNotIn("Entry 2: TIDAK ADA (", text)

    def test_configured_vs_null_nominal_simulation_block(self) -> None:
        settings_with = _make_settings(reference_margin_total_usdt=Decimal("1000"))
        long_with = _make_candidate(
            direction="long",
            symbol="SOLUSDT",
            with_allocation=True,
            warnings=("Entry 1 di bawah minQty.",),
            min_qty_ok=False,
        )
        short_with = _make_candidate(direction="short", symbol="DOGEUSDT", with_allocation=True)
        built_with = build_signal_report(
            settings=settings_with,
            report_time=self.report_time,
            analysis_time=self.analysis_time,
            issuance_time=self.issuance_time,
            long_candidate=long_with,
            short_candidate=short_with,
        )
        text_with = built_with.messages[0]
        self.assertIn("Simulasi Alokasi (Estimasi):", text_with)
        self.assertIn("Margin Indikatif (1.5% dari 1,000.00 USDT): 15.00 USDT", text_with)
        self.assertIn("[PERINGATAN: di bawah minQty]", text_with)
        self.assertIn("Peringatan: Entry 1 di bawah minQty.", text_with)

        settings_null = _make_settings(reference_margin_total_usdt=None)
        long_null = _make_candidate(direction="long", symbol="SOLUSDT", with_allocation=False)
        short_null = _make_candidate(direction="short", symbol="DOGEUSDT", with_allocation=False)
        built_null = build_signal_report(
            settings=settings_null,
            report_time=self.report_time,
            analysis_time=self.analysis_time,
            issuance_time=self.issuance_time,
            long_candidate=long_null,
            short_candidate=short_null,
        )
        text_null = built_null.messages[0]
        self.assertIn("Simulasi nominal: TIDAK DIKONFIGURASI", text_null)
        self.assertNotIn("Simulasi Alokasi (Estimasi):", text_null)
        self.assertNotIn("Margin Indikatif", text_null)

    def test_partial_direction_disclosure_and_cross_risk_block(self) -> None:
        settings = _make_settings()
        long_c = _make_candidate(direction="long", symbol="SOLUSDT")
        short_c = _make_candidate(direction="short", symbol="DOGEUSDT")
        failed_short = _make_verification("short", "DOGEUSDT", passed=False, reason="harga menyentuh entry_1")

        built = build_signal_report(
            settings=settings,
            report_time=self.report_time,
            analysis_time=self.analysis_time,
            issuance_time=self.issuance_time,
            long_candidate=long_c,
            short_candidate=short_c,
            long_verification=_make_verification("long", "SOLUSDT", passed=True),
            short_verification=failed_short,
        )
        self.assertTrue(built.is_partial)
        text = built.messages[0]
        self.assertIn("Status Sinyal: PARSIAL (Hanya LONG tersedia; SHORT tidak tersedia)", text)
        self.assertNotIn("Status Sinyal: LENGKAP", text)
        self.assertIn("[SHORT] — TIDAK TERSEDIA", text)
        self.assertIn("Alasan: harga menyentuh entry_1", text)

        # Mandatory Cross risk disclosure points
        self.assertIn("Pengungkapan Risiko (CROSS):", text)
        self.assertIn("saldo margin bersama", text)
        self.assertIn("bukan batas kerugian maksimum", text)
        self.assertIn("fee transaksi, funding rate, dan slippage", text)
        self.assertIn("tidak menjamin order akan terisi", text)
        self.assertIn("read-only", text)
        self.assertIn("secara manual", text)

    def test_failure_status_report_and_secret_sanitization(self) -> None:
        redactor = AnalyzerSecretRedactor(
            telegram_bot_token="12345:SECRET_BOT_TOKEN",
            ai_api_key="sk-ant-SECRET_AI_KEY",
        )
        msgs = build_failure_report(
            reason="Permintaan gagal ke https://api.telegram.org/bot12345:SECRET_BOT_TOKEN/sendMessage key=sk-ant-SECRET_AI_KEY\nbaris baru",
            failure_time=self.issuance_time,
            report_time=self.report_time,
            long_unavailable_reason="Data kedaluwarsa",
            short_unavailable_reason="Tidak ada kandidat",
            redactor=redactor,
        )
        self.assertEqual(len(msgs), 1)
        text = msgs[0]
        self.assertLessEqual(len(text), TELEGRAM_MAX_CHARS)
        self.assertIn("STATUS ANALISIS SCALPING FUTURES (USDⓈ-M)", text)
        self.assertIn("TIDAK ADA SINYAL DITERBITKAN", text)
        self.assertNotIn("SECRET_BOT_TOKEN", text)
        self.assertNotIn("SECRET_AI_KEY", text)
        self.assertIn("[LONG] — TIDAK TERSEDIA: Data kedaluwarsa", text)
        self.assertIn("[SHORT] — TIDAK TERSEDIA: Tidak ada kandidat", text)

    def test_4096_char_enforcement_and_deterministic_split_at_short_boundary(self) -> None:
        settings = _make_settings()
        # Craft a candidate with many long warnings so single message exceeds 4096 even after reason tightening
        long_warnings = tuple(f"Peringatan panjang #{i} " + ("X" * 110) for i in range(18))
        short_warnings = tuple(f"Peringatan short #{i} " + ("Y" * 110) for i in range(10))

        long_c = _make_candidate(
            direction="long",
            symbol="SOLUSDT",
            warnings=long_warnings,
        )
        short_c = _make_candidate(
            direction="short",
            symbol="DOGEUSDT",
            warnings=short_warnings,
        )

        built = build_signal_report(
            settings=settings,
            report_time=self.report_time,
            analysis_time=self.analysis_time,
            issuance_time=self.issuance_time,
            long_candidate=long_c,
            short_candidate=short_c,
        )
        self.assertEqual(len(built.messages), 2)
        for msg in built.messages:
            self.assertLessEqual(len(msg), TELEGRAM_MAX_CHARS)
        self.assertIn("[LONG] SOLUSDT", built.messages[0])
        self.assertNotIn("[SHORT] DOGEUSDT", built.messages[0])
        self.assertTrue(built.messages[1].startswith("[SHORT] DOGEUSDT"))
        self.assertIn("Pengungkapan Risiko (CROSS):", built.messages[1])


if __name__ == "__main__":
    unittest.main()

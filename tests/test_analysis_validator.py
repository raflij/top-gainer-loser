"""Unit tests for analyzer.analysis_validator."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import unittest

from analyzer.analysis_validator import (
    AnalysisValidationError,
    RR_STATUS_BELOW_TARGET,
    RR_STATUS_MET,
    validate_ai_output,
)
from analyzer.market_data import (
    EndpointTrace,
    InitialMarketDataBundle,
    SymbolFilters,
    SymbolMarketSnapshot,
)
from analyzer.settings import AnalyzerSettings


def _make_settings(
    *,
    reference_margin_total_usdt: Decimal | None = Decimal("1000"),
    allocation_pct: Decimal = Decimal("2.0"),
    target_rr: Decimal = Decimal("1.5"),
    split_1: Decimal = Decimal("50"),
    split_2: Decimal = Decimal("50"),
) -> AnalyzerSettings:
    return AnalyzerSettings(
        telegram_allowed_user_ids=(123456,),
        max_report_age_minutes=60,
        signal_validity_minutes=5,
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
        target_rr=target_rr,
        entry_allocation_split={"entry_1": split_1, "entry_2": split_2},
        reference_margin_total_usdt=reference_margin_total_usdt,
    )


def _trace(endpoint: str = "/fapi/v1/time") -> EndpointTrace:
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    return EndpointTrace(
        endpoint=endpoint,
        symbol=None,
        request_started_utc=now,
        request_ended_utc=now,
        received_monotonic=100.0,
        exchange_time_ms=1796126400000,
    )


def _snapshot(
    symbol: str,
    *,
    last_price: Decimal,
    tick_size: Decimal = Decimal("0.01"),
    step_size: Decimal = Decimal("0.1"),
    min_qty: Decimal = Decimal("0.1"),
    max_qty: Decimal = Decimal("10000"),
    min_notional: Decimal = Decimal("5"),
) -> SymbolMarketSnapshot:
    return SymbolMarketSnapshot(
        symbol=symbol,
        filters=SymbolFilters(
            symbol=symbol,
            tick_size=tick_size,
            step_size=step_size,
            min_qty=min_qty,
            max_qty=max_qty,
            min_notional=min_notional,
        ),
        last_price=last_price,
        price_change_percent=Decimal("5.0"),
        quote_volume_24h=Decimal("50000000"),
        mark_price=last_price,
        funding_rate=Decimal("0.0001"),
        best_bid_price=last_price - tick_size,
        best_bid_qty=Decimal("10"),
        best_ask_price=last_price + tick_size,
        best_ask_qty=Decimal("10"),
        klines={},
        traces=(_trace("/fapi/v1/ticker/24hr"),),
    )


def _bundle(
    *,
    strongest: tuple[SymbolMarketSnapshot, ...] | None = None,
    weakest: tuple[SymbolMarketSnapshot, ...] | None = None,
) -> InitialMarketDataBundle:
    btc = _snapshot("BTCUSDT", last_price=Decimal("90000"))
    if strongest is None:
        strongest = (_snapshot("SOLUSDT", last_price=Decimal("100.00")),)
    if weakest is None:
        weakest = (_snapshot("DOGEUSDT", last_price=Decimal("0.2000"), tick_size=Decimal("0.0001"), step_size=Decimal("1"), min_qty=Decimal("1")),)
    return InitialMarketDataBundle(
        server_time_ms=1796126400000,
        server_time_received_monotonic=100.0,
        server_time_trace=_trace("/fapi/v1/time"),
        exchange_info_trace=_trace("/fapi/v1/exchangeInfo"),
        btc_context=btc,
        strongest=strongest,
        weakest=weakest,
        invalid_symbols=(),
    )


def _valid_long_dict() -> dict:
    return {
        "symbol": "SOLUSDT",
        "confidence": "TINGGI",
        "entry_1": Decimal("99.00"),
        "entry_2": Decimal("98.00"),
        "stop_loss": Decimal("96.00"),
        "take_profit": [Decimal("105.00"), Decimal("108.00")],
        "reason": ["Momentum kuat", "Pullback sehat"],
    }


def _valid_short_dict() -> dict:
    return {
        "symbol": "DOGEUSDT",
        "confidence": "SEDANG",
        "entry_1": Decimal("0.2050"),
        "entry_2": Decimal("0.2100"),
        "stop_loss": Decimal("0.2150"),
        "take_profit": [Decimal("0.1850"), Decimal("0.1750")],
        "reason": ["Distribusi di resistance"],
    }


class AnalysisValidatorTests(unittest.TestCase):
    def test_valid_two_entry_long_and_short_with_allocation(self) -> None:
        settings = _make_settings(
            reference_margin_total_usdt=Decimal("1000"),
            allocation_pct=Decimal("2.0"),
            target_rr=Decimal("1.5"),
            split_1=Decimal("50"),
            split_2=Decimal("50"),
        )
        result = validate_ai_output(
            {"long": _valid_long_dict(), "short": _valid_short_dict()},
            _bundle(),
            settings,
        )
        self.assertIsNotNone(result.long_candidate)
        self.assertIsNotNone(result.short_candidate)

        long_c = result.long_candidate
        assert long_c is not None
        # Entry 1 RR: (105 - 99) / (99 - 96) = 6 / 3 = 2.0
        self.assertEqual(long_c.entry_1.gross_rr, Decimal("2"))
        self.assertEqual(long_c.entry_1.rr_status, RR_STATUS_MET)
        # Entry 2 RR: (105 - 98) / (98 - 96) = 7 / 2 = 3.5
        assert long_c.entry_2 is not None
        self.assertEqual(long_c.entry_2.gross_rr, Decimal("3.5"))
        self.assertEqual(long_c.entry_2.rr_status, RR_STATUS_MET)

        # Indicative margin = 1000 * 2% = 20; Notional = 20 * 20 = 400; Split 50/50 => 200 each
        assert long_c.allocation is not None
        self.assertEqual(long_c.allocation.indicative_margin_usdt, Decimal("20"))
        self.assertEqual(long_c.allocation.indicative_notional_usdt, Decimal("400"))
        self.assertEqual(long_c.entry_1.notional_usdt, Decimal("200"))
        # 200 / 99 = 2.0202... -> rounded down to step 0.1 = 2.0
        self.assertEqual(long_c.entry_1.estimated_qty, Decimal("2.0"))
        # 200 / 98 = 2.0408... -> rounded down to step 0.1 = 2.0
        self.assertEqual(long_c.entry_2.estimated_qty, Decimal("2.0"))
        # Weighted avg = (2*99 + 2*98) / 4 = 98.5
        self.assertEqual(long_c.allocation.simulated_avg_entry, Decimal("98.5"))
        # Combined RR = (105 - 98.5) / (98.5 - 96) = 6.5 / 2.5 = 2.6
        self.assertEqual(long_c.allocation.combined_gross_rr, Decimal("2.6"))
        self.assertEqual(long_c.allocation.combined_rr_status, RR_STATUS_MET)

    def test_null_reference_margin_sets_allocation_fields_to_none(self) -> None:
        settings = _make_settings(reference_margin_total_usdt=None)
        result = validate_ai_output(
            {"long": _valid_long_dict(), "short": _valid_short_dict()},
            _bundle(),
            settings,
        )
        long_c = result.long_candidate
        assert long_c is not None
        self.assertIsNone(long_c.allocation)
        self.assertIsNone(long_c.entry_1.notional_usdt)
        self.assertIsNone(long_c.entry_1.estimated_qty)
        self.assertIsNone(long_c.entry_1.min_qty_ok)
        self.assertIsNone(long_c.entry_1.min_notional_ok)
        assert long_c.entry_2 is not None
        self.assertIsNone(long_c.entry_2.estimated_qty)

    def test_single_entry_uses_100_pct_notional_and_compliance_flags(self) -> None:
        settings = _make_settings(reference_margin_total_usdt=Decimal("100"))
        # margin = 2, notional = 40. For SOLUSDT at 99, qty = 0.4, notional = 39.6
        # With min_notional = 50 -> min_notional_ok = False
        bundle = _bundle(
            strongest=(
                _snapshot(
                    "SOLUSDT",
                    last_price=Decimal("100.00"),
                    min_qty=Decimal("1.0"),
                    min_notional=Decimal("50"),
                ),
            )
        )
        long_one = _valid_long_dict()
        long_one["entry_2"] = None
        result = validate_ai_output(
            {"long": long_one, "short": _valid_short_dict()},
            bundle,
            settings,
        )
        long_c = result.long_candidate
        assert long_c is not None
        self.assertIsNone(long_c.entry_2)
        self.assertEqual(long_c.entry_1.notional_usdt, Decimal("40"))
        self.assertEqual(long_c.entry_1.estimated_qty, Decimal("0.4"))
        self.assertFalse(long_c.entry_1.min_qty_ok)
        self.assertTrue(long_c.entry_1.max_qty_ok)
        self.assertFalse(long_c.entry_1.min_notional_ok)
        assert long_c.allocation is not None
        self.assertEqual(long_c.allocation.simulated_avg_entry, Decimal("99.00"))
        self.assertTrue(any("minQty" in w for w in long_c.warnings))
        self.assertTrue(any("MIN_NOTIONAL" in w for w in long_c.warnings))

    def test_below_target_rr_remains_visible_with_warning(self) -> None:
        settings = _make_settings(target_rr=Decimal("3.0"), reference_margin_total_usdt=None)
        result = validate_ai_output(
            {"long": _valid_long_dict(), "short": _valid_short_dict()},
            _bundle(),
            settings,
        )
        long_c = result.long_candidate
        assert long_c is not None
        self.assertEqual(long_c.entry_1.rr_status, RR_STATUS_BELOW_TARGET)
        self.assertTrue(any("di bawah target" in w for w in long_c.warnings))

    def test_schema_and_extra_field_rejection(self) -> None:
        settings = _make_settings()
        with self.assertRaises(AnalysisValidationError):
            validate_ai_output(
                {"long": _valid_long_dict(), "short": _valid_short_dict(), "extra": 1},
                _bundle(),
                settings,
            )
        bad_long = _valid_long_dict()
        bad_long["unexpected"] = "x"
        with self.assertRaises(AnalysisValidationError):
            validate_ai_output(
                {"long": bad_long, "short": _valid_short_dict()},
                _bundle(),
                settings,
            )

    def test_null_rules_empty_group_vs_replacement_lock(self) -> None:
        settings = _make_settings()
        # Rejected when group is non-empty and direction is requested
        with self.assertRaises(AnalysisValidationError):
            validate_ai_output(
                {"long": None, "short": _valid_short_dict()},
                _bundle(),
                settings,
            )
        # Allowed when group is empty
        res_empty = validate_ai_output(
            {"long": None, "short": _valid_short_dict()},
            _bundle(strongest=()),
            settings,
        )
        self.assertIsNone(res_empty.long_candidate)
        self.assertEqual(res_empty.long_null_reason, "empty_valid_group")

        # Allowed when direction is locked/not requested
        res_locked = validate_ai_output(
            {"long": None, "short": _valid_short_dict()},
            _bundle(),
            settings,
            requested_directions=("short",),
        )
        self.assertIsNone(res_locked.long_candidate)
        self.assertEqual(res_locked.long_null_reason, "direction_not_requested")

        # Rejected if locked direction returns non-null
        with self.assertRaises(AnalysisValidationError):
            validate_ai_output(
                {"long": _valid_long_dict(), "short": _valid_short_dict()},
                _bundle(),
                settings,
                requested_directions=("short",),
            )

    def test_group_membership_and_identical_symbol_and_excluded_rejection(self) -> None:
        settings = _make_settings()
        # Wrong group (DOGEUSDT in long)
        bad_long = _valid_long_dict()
        bad_long["symbol"] = "DOGEUSDT"
        with self.assertRaises(AnalysisValidationError):
            validate_ai_output(
                {"long": bad_long, "short": _valid_short_dict()},
                _bundle(),
                settings,
            )

        # Identical symbol across groups
        sol_short = _valid_short_dict()
        sol_short["symbol"] = "SOLUSDT"
        sol_short["entry_1"] = Decimal("101.00")
        sol_short["entry_2"] = Decimal("102.00")
        sol_short["stop_loss"] = Decimal("105.00")
        sol_short["take_profit"] = [Decimal("95.00")]
        with self.assertRaises(AnalysisValidationError):
            validate_ai_output(
                {"long": _valid_long_dict(), "short": sol_short},
                _bundle(
                    weakest=(_snapshot("SOLUSDT", last_price=Decimal("100.00")),)
                ),
                settings,
            )

        # Excluded symbol
        with self.assertRaises(AnalysisValidationError):
            validate_ai_output(
                {"long": _valid_long_dict(), "short": None},
                _bundle(
                    strongest=(
                        _snapshot("SOLUSDT", last_price=Decimal("100.00")),
                        _snapshot("AVAXUSDT", last_price=Decimal("50.00")),
                    ),
                    weakest=(),
                ),
                settings,
                excluded_symbols=("SOLUSDT",),
            )

    def test_numeric_bool_string_float_and_tick_size_rejection(self) -> None:
        settings = _make_settings()
        for bad_val in (True, "99.00", 99.0, Decimal("0"), Decimal("-1"), Decimal("NaN"), Decimal("Infinity")):
            bad_long = _valid_long_dict()
            bad_long["entry_1"] = bad_val
            with self.assertRaises(AnalysisValidationError):
                validate_ai_output(
                    {"long": bad_long, "short": _valid_short_dict()},
                    _bundle(),
                    settings,
                )

        # Off-tick price (tickSize = 0.01, price = 99.005)
        off_tick_long = _valid_long_dict()
        off_tick_long["entry_1"] = Decimal("99.005")
        with self.assertRaises(AnalysisValidationError):
            validate_ai_output(
                {"long": off_tick_long, "short": _valid_short_dict()},
                _bundle(),
                settings,
            )

    def test_price_ordering_violations_rejected(self) -> None:
        settings = _make_settings()
        # LONG: entry_1 >= last_price
        bad_long = _valid_long_dict()
        bad_long["entry_1"] = Decimal("100.00")
        with self.assertRaises(AnalysisValidationError):
            validate_ai_output(
                {"long": bad_long, "short": _valid_short_dict()},
                _bundle(),
                settings,
            )

        # LONG: duplicate entry_1 == entry_2
        dup_entry = _valid_long_dict()
        dup_entry["entry_2"] = Decimal("99.00")
        with self.assertRaises(AnalysisValidationError):
            validate_ai_output(
                {"long": dup_entry, "short": _valid_short_dict()},
                _bundle(),
                settings,
            )

        # LONG: non-ascending TP
        bad_tp = _valid_long_dict()
        bad_tp["take_profit"] = [Decimal("108.00"), Decimal("105.00")]
        with self.assertRaises(AnalysisValidationError):
            validate_ai_output(
                {"long": bad_tp, "short": _valid_short_dict()},
                _bundle(),
                settings,
            )

        # SHORT: non-descending TP
        bad_short_tp = _valid_short_dict()
        bad_short_tp["take_profit"] = [Decimal("0.1750"), Decimal("0.1850")]
        with self.assertRaises(AnalysisValidationError):
            validate_ai_output(
                {"long": _valid_long_dict(), "short": bad_short_tp},
                _bundle(),
                settings,
            )


if __name__ == "__main__":
    unittest.main()

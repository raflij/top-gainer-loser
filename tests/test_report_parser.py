"""Unit tests for analyzer.report_parser."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

import main
from analyzer.report_parser import (
    ParsedMarketReport,
    ReportParseError,
    parse_market_report,
    parse_report_timestamp,
)


def _make_legacy_report(
    timestamp_line: str = "01 Desember 2026 | 00:00 UTC",
) -> str:
    ranking = main.MarketRanking(
        strongest=(
            main.RankingCandidate(
                symbol="BTCUSDT",
                price_change_percent=Decimal("5.43"),
                last_price=Decimal("95123.4"),
                quote_volume=Decimal("1234567890.12"),
                tick_size=Decimal("0.1"),
            ),
            main.RankingCandidate(
                symbol="ETHUSDT",
                price_change_percent=Decimal("4.10"),
                last_price=Decimal("3456.78"),
                quote_volume=Decimal("987654321.00"),
                tick_size=Decimal("0.01"),
            ),
            main.RankingCandidate(
                symbol="SOLUSDT",
                price_change_percent=Decimal("3.20"),
                last_price=Decimal("210.50"),
                quote_volume=Decimal("456789012.34"),
                tick_size=Decimal("0.01"),
            ),
            main.RankingCandidate(
                symbol="BNBUSDT",
                price_change_percent=Decimal("2.05"),
                last_price=Decimal("650.00"),
                quote_volume=Decimal("234567890.50"),
                tick_size=Decimal("0.01"),
            ),
            main.RankingCandidate(
                symbol="XRPUSDT",
                price_change_percent=Decimal("0.00"),
                last_price=Decimal("1.2345"),
                quote_volume=Decimal("100000000.00"),
                tick_size=Decimal("0.0001"),
            ),
        ),
        weakest=(
            main.RankingCandidate(
                symbol="DOGEUSDT",
                price_change_percent=Decimal("-6.78"),
                last_price=Decimal("0.31234"),
                quote_volume=Decimal("321654987.65"),
                tick_size=Decimal("0.00001"),
            ),
            main.RankingCandidate(
                symbol="ADAUSDT",
                price_change_percent=Decimal("-5.12"),
                last_price=Decimal("0.8765"),
                quote_volume=Decimal("150000000.00"),
                tick_size=Decimal("0.0001"),
            ),
            main.RankingCandidate(
                symbol="AVAXUSDT",
                price_change_percent=Decimal("-4.01"),
                last_price=Decimal("42.100"),
                quote_volume=Decimal("120000000.25"),
                tick_size=Decimal("0.001"),
            ),
            main.RankingCandidate(
                symbol="LINKUSDT",
                price_change_percent=Decimal("-3.33"),
                last_price=Decimal("18.450"),
                quote_volume=Decimal("95000000.10"),
                tick_size=Decimal("0.001"),
            ),
            main.RankingCandidate(
                symbol="SUIUSDT",
                price_change_percent=Decimal("-2.15"),
                last_price=Decimal("3.4560"),
                quote_volume=Decimal("80000000.00"),
                tick_size=Decimal("0.0001"),
            ),
        ),
    )
    report = main.build_report(ranking, datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc))
    if timestamp_line != "01 Desember 2026 | 00:00 UTC":
        report = report.replace("01 Desember 2026 | 00:00 UTC", timestamp_line, 1)
    return report


class ReportParserTests(unittest.TestCase):
    def test_parses_real_legacy_report_fixture(self) -> None:
        report_text = _make_legacy_report()
        received = datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc)
        parsed = parse_market_report(report_text, received_time=received)

        self.assertIsInstance(parsed, ParsedMarketReport)
        self.assertEqual(parsed.report_time, datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(parsed.source_timezone_label, "UTC")
        self.assertEqual(len(parsed.strongest), 5)
        self.assertEqual(len(parsed.weakest), 5)

        self.assertEqual(
            [e.symbol for e in parsed.strongest],
            ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT"],
        )
        self.assertEqual(
            [e.symbol for e in parsed.weakest],
            ["DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT"],
        )

        btc = parsed.strongest[0]
        self.assertEqual(btc.position, 1)
        self.assertEqual(btc.price_change_percent, Decimal("5.4"))
        self.assertEqual(btc.report_price, Decimal("95123.4"))
        self.assertEqual(btc.quote_volume_usdt, Decimal("1234567890.12"))

        xrp = parsed.strongest[4]
        self.assertEqual(xrp.price_change_percent, Decimal("0.0"))

    def test_parses_wib_and_all_indonesian_months(self) -> None:
        for index, month_name in enumerate(main.INDONESIAN_MONTH_NAMES, start=1):
            ts_line = f"15 {month_name} 2026 | 14:30 WIB"
            dt, label = parse_report_timestamp(ts_line)
            self.assertEqual(label, "WIB")
            self.assertEqual(dt.tzinfo, timezone.utc)
            self.assertEqual(dt, datetime(2026, index, 15, 7, 30, tzinfo=timezone.utc))

        report_text = _make_legacy_report("01 Desember 2026 | 07:00 WIB")
        parsed = parse_market_report(
            report_text,
            now_fn=lambda: datetime(2026, 12, 1, 0, 10, tzinfo=timezone.utc),
        )
        self.assertEqual(parsed.report_time, datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(parsed.source_timezone_label, "WIB")

    def test_rejects_missing_or_unsupported_timezone(self) -> None:
        for bad_ts in (
            "01 Desember 2026 | 00:00",
            "01 Desember 2026 | 00:00 WITA",
            "01 Desember 2026 | 00:00 EST",
        ):
            with self.assertRaises(ReportParseError) as ctx:
                parse_market_report(
                    _make_legacy_report(bad_ts),
                    received_time=datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc),
                )
            self.assertIn(ctx.exception.reason, {"missing_timezone", "unsupported_timezone"})

    def test_rejects_stale_and_future_timestamps(self) -> None:
        report_text = _make_legacy_report("01 Desember 2026 | 00:00 UTC")

        # 61 minutes old -> rejected
        with self.assertRaises(ReportParseError) as ctx:
            parse_market_report(
                report_text,
                max_report_age_minutes=60,
                received_time=datetime(2026, 12, 1, 1, 1, tzinfo=timezone.utc),
            )
        self.assertEqual(ctx.exception.reason, "report_too_old")

        # Exactly 60 minutes old -> accepted
        parsed = parse_market_report(
            report_text,
            max_report_age_minutes=60,
            received_time=datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(parsed.report_time, datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc))

        # 121 seconds in the future -> rejected
        with self.assertRaises(ReportParseError) as ctx:
            parse_market_report(
                report_text,
                received_time=datetime(2026, 11, 30, 23, 57, 59, tzinfo=timezone.utc),
            )
        self.assertEqual(ctx.exception.reason, "report_in_future")

        # 120 seconds in the future -> accepted
        parsed_skew = parse_market_report(
            report_text,
            received_time=datetime(2026, 11, 30, 23, 58, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(parsed_skew.report_time, datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc))

    def test_allows_market_wide_same_sign_changes(self) -> None:
        all_negative = _make_legacy_report().replace("+5.4%", "-0.1%").replace("+4.1%", "-0.2%").replace("+3.2%", "-0.3%").replace("+2.1%", "-0.4%").replace("0.0%", "-0.5%")
        parsed = parse_market_report(
            all_negative,
            received_time=datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc),
        )
        self.assertTrue(all(e.price_change_percent < 0 for e in parsed.strongest))
        self.assertTrue(all(e.price_change_percent < 0 for e in parsed.weakest))

    def test_rejects_duplicates_within_and_across_groups(self) -> None:
        dup_within = _make_legacy_report().replace("ETHUSDT", "BTCUSDT", 1)
        with self.assertRaises(ReportParseError) as ctx:
            parse_market_report(dup_within, received_time=datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc))
        self.assertEqual(ctx.exception.reason, "duplicate_symbol")

        dup_across = _make_legacy_report().replace("DOGEUSDT", "BTCUSDT", 1)
        with self.assertRaises(ReportParseError) as ctx:
            parse_market_report(dup_across, received_time=datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc))
        self.assertEqual(ctx.exception.reason, "duplicate_symbol")

    def test_rejects_wrong_group_counts(self) -> None:
        lines = _make_legacy_report().splitlines()
        four_strongest = "\n".join(line for line in lines if "XRPUSDT" not in line)
        with self.assertRaises(ReportParseError) as ctx:
            parse_market_report(four_strongest, received_time=datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc))
        self.assertEqual(ctx.exception.reason, "invalid_strongest_count")

        six_weakest = _make_legacy_report().replace(
            "▼ 5. SUIUSDT | -2.2% | Harga: 3.4560 USDT | Volume 24J: 80,000,000.00 USDT",
            "▼ 5. SUIUSDT | -2.2% | Harga: 3.4560 USDT | Volume 24J: 80,000,000.00 USDT\n"
            "▼ 6. APTUSDT | -1.5% | Harga: 10.0000 USDT | Volume 24J: 50,000,000.00 USDT",
        )
        with self.assertRaises(ReportParseError) as ctx:
            parse_market_report(six_weakest, received_time=datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc))
        self.assertEqual(ctx.exception.reason, "invalid_weakest_count")

    def test_rejects_multiple_headers_sections_and_timestamps(self) -> None:
        base = _make_legacy_report()
        received = datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc)

        with self.assertRaises(ReportParseError) as ctx:
            parse_market_report(main.REPORT_TITLE + "\n" + base, received_time=received)
        self.assertEqual(ctx.exception.reason, "multiple_report_headers")

        with self.assertRaises(ReportParseError) as ctx:
            parse_market_report(
                base.replace(main.REPORT_WEAKEST_HEADING, main.REPORT_STRONGEST_HEADING, 1),
                received_time=received,
            )
        self.assertEqual(ctx.exception.reason, "duplicate_strongest_section")

        with self.assertRaises(ReportParseError) as ctx:
            parse_market_report(
                base.replace(
                    "01 Desember 2026 | 00:00 UTC",
                    "01 Desember 2026 | 00:00 UTC\n01 Desember 2026 | 01:00 UTC",
                    1,
                ),
                received_time=received,
            )
        self.assertEqual(ctx.exception.reason, "multiple_report_timestamps")

    def test_rejects_malformed_numbers_nan_infinity_and_missing_fields(self) -> None:
        base = _make_legacy_report()
        received = datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc)

        for bad_text in (
            base.replace("1,234,567,890.12", "1,23,456.12"),
            base.replace("1,234,567,890.12", "100,50"),
            base.replace("95123.4", "NaN"),
            base.replace("95123.4", "Infinity"),
            base.replace("+5.4%", "NaN%"),
            base.replace(" | Volume 24J: 1,234,567,890.12 USDT", ""),
        ):
            with self.assertRaises(ReportParseError):
                parse_market_report(bad_text, received_time=received)

    def test_rejects_non_positive_price_and_invalid_symbol(self) -> None:
        base = _make_legacy_report()
        received = datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc)

        with self.assertRaises(ReportParseError) as ctx:
            parse_market_report(base.replace("95123.4", "0.0"), received_time=received)
        self.assertEqual(ctx.exception.reason, "non_positive_price")

        with self.assertRaises(ReportParseError) as ctx:
            parse_market_report(base.replace("BTCUSDT", "BTCBUSD"), received_time=received)
        self.assertEqual(ctx.exception.reason, "invalid_symbol")

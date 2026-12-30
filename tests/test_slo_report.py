"""Tests for SLO report rendering, weekly rollups, contributors, and anomalies."""

from __future__ import annotations

import json
import math
import unittest
from datetime import date, datetime, timedelta, timezone

from flowforge.slo import (
    AnomalyResult,
    BucketSeries,
    DailyRecord,
    ErrorContributor,
    LabeledError,
    SloDefinition,
    SloReport,
    SloReportEntry,
    SloStatus,
    SloValidationError,
    aggregate_weekly,
    anomaly_days,
    build_slo_entry,
    build_slo_report,
    daily_records,
    detect_anomalies,
    render_json_dict,
    render_markdown,
    top_error_contributors,
)


UTC = timezone.utc
BASE = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


class FakeClock:
    """Deterministic clock for report generation tests."""

    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        """Return the current fake time."""

        return self.current


def hourly_series(
    start: datetime,
    hours: int,
    good_per_hour: float,
    bad_per_hour: float,
) -> BucketSeries:
    """Build an hourly series whose buckets fall within [start, start + hours)."""

    series = BucketSeries("1h")
    for index in range(hours):
        timestamp = start + timedelta(hours=index, minutes=30)
        series.record(timestamp, good=good_per_hour, bad=bad_per_hour)
    return series


def ratio_records(bad_values: list[float], *, start: date = date(2026, 1, 1)) -> list[DailyRecord]:
    """Build one daily record per bad count out of 100 events."""

    return [
        DailyRecord(start + timedelta(days=index), 100 - bad, bad)
        for index, bad in enumerate(bad_values)
    ]


class DailyRecordTests(unittest.TestCase):
    def test_daily_record_properties_and_normalization(self) -> None:
        record = DailyRecord(datetime(2026, 1, 5, 12, tzinfo=UTC), 90, 10)  # type: ignore[arg-type]
        self.assertEqual(record.day, date(2026, 1, 5))
        self.assertEqual(record.total, 100.0)
        self.assertAlmostEqual(record.observed, 0.9)
        self.assertAlmostEqual(record.error_ratio, 0.1)
        self.assertEqual(record.to_dict()["day"], "2026-01-05")

    def test_daily_record_accepts_iso_day_string(self) -> None:
        record = DailyRecord("2026-01-05", 4, 1)  # type: ignore[arg-type]
        self.assertEqual(record.day, date(2026, 1, 5))

    def test_daily_record_zero_traffic(self) -> None:
        record = DailyRecord(date(2026, 1, 5), 0, 0)
        self.assertEqual(record.observed, 1.0)
        self.assertEqual(record.error_ratio, 0.0)

    def test_daily_record_validates_counts_and_labels(self) -> None:
        cases = (
            (date(2026, 1, 5), -1, 0, {}),
            (date(2026, 1, 5), 1, -1, {}),
            (date(2026, 1, 5), math.nan, 0, {}),
            (date(2026, 1, 5), 1, 0, {"": 1}),
            (date(2026, 1, 5), 1, 0, {"timeout": -1}),
        )
        for day, good, bad, labels in cases:
            with self.subTest(good=good, bad=bad, labels=labels):
                with self.assertRaises(SloValidationError):
                    DailyRecord(day, good, bad, error_labels=labels)


class WeeklySummaryTests(unittest.TestCase):
    def test_weekly_summary_aggregates_iso_weeks(self) -> None:
        records = [
            DailyRecord(date(2026, 1, 5), 90, 10),
            DailyRecord(date(2026, 1, 7), 80, 20),
            DailyRecord(date(2026, 1, 12), 100, 0),
        ]
        summaries = aggregate_weekly(records)
        self.assertEqual(len(summaries), 2)
        first = summaries[0]
        self.assertEqual(first.week_start, date(2026, 1, 5))
        self.assertEqual(first.week_end, date(2026, 1, 11))
        self.assertEqual(first.good, 170.0)
        self.assertEqual(first.bad, 30.0)
        self.assertEqual(first.total, 200.0)
        self.assertAlmostEqual(first.observed, 0.85)
        self.assertAlmostEqual(first.error_ratio, 0.15)
        self.assertEqual(first.days, 2)

    def test_weekly_summary_counts_unique_days(self) -> None:
        records = [
            DailyRecord(date(2026, 1, 5), 10, 0),
            DailyRecord(date(2026, 1, 5), 20, 1),
        ]
        summary = aggregate_weekly(records)[0]
        self.assertEqual(summary.days, 1)
        self.assertEqual(summary.total, 31.0)

    def test_weekly_summary_sorts_out_of_order_records(self) -> None:
        records = [
            DailyRecord(date(2026, 1, 12), 100, 0),
            DailyRecord(date(2026, 1, 5), 90, 10),
        ]
        summaries = aggregate_weekly(records)
        self.assertEqual([item.week_start for item in summaries], [date(2026, 1, 5), date(2026, 1, 12)])

    def test_weekly_summary_empty_input(self) -> None:
        self.assertEqual(aggregate_weekly([]), [])

    def test_weekly_summary_serialization(self) -> None:
        summary = aggregate_weekly([DailyRecord(date(2026, 1, 5), 9, 1)])[0]
        payload = summary.to_dict()
        self.assertEqual(payload["week_start"], "2026-01-05")
        self.assertEqual(payload["week_end"], "2026-01-11")
        self.assertEqual(payload["total"], 10.0)


class ErrorContributorTests(unittest.TestCase):
    def test_top_error_contributors_sorts_by_count_and_computes_share(self) -> None:
        contributors = top_error_contributors(
            [LabeledError("timeout", 5), LabeledError("db", 3), LabeledError("auth", 2)]
        )
        self.assertEqual([item.label for item in contributors], ["timeout", "db", "auth"])
        self.assertAlmostEqual(contributors[0].share, 0.5)
        self.assertAlmostEqual(contributors[0].share_percent, 50.0)
        self.assertAlmostEqual(contributors[2].share, 0.2)
        self.assertIsInstance(contributors[0], ErrorContributor)

    def test_top_error_contributors_breaks_ties_by_label(self) -> None:
        contributors = top_error_contributors([LabeledError("z", 2), LabeledError("a", 2)])
        self.assertEqual([item.label for item in contributors], ["a", "z"])

    def test_top_error_contributors_applies_limit(self) -> None:
        contributors = top_error_contributors(
            [LabeledError("a", 5), LabeledError("b", 3), LabeledError("c", 1)],
            limit=2,
        )
        self.assertEqual([item.label for item in contributors], ["a", "b"])

    def test_top_error_contributors_reads_daily_error_labels(self) -> None:
        records = [
            DailyRecord(date(2026, 1, 5), 90, 4, error_labels={"timeout": 3, "db": 1}),
            DailyRecord(date(2026, 1, 6), 95, 1, error_labels={"timeout": 1}),
        ]
        contributors = top_error_contributors(records)
        self.assertEqual([(item.label, item.count) for item in contributors], [("timeout", 4.0), ("db", 1.0)])
        self.assertAlmostEqual(contributors[0].share, 0.8)

    def test_top_error_contributors_accepts_tuples_and_mappings(self) -> None:
        from_tuples = top_error_contributors([("timeout", 3), ("db", 1)])
        from_mapping = top_error_contributors({"timeout": 3, "db": 1})
        self.assertEqual(
            [(item.label, item.count) for item in from_tuples],
            [(item.label, item.count) for item in from_mapping],
        )

    def test_top_error_contributors_empty_or_zero_counts(self) -> None:
        self.assertEqual(top_error_contributors([]), [])
        self.assertEqual(top_error_contributors([LabeledError("x", 0)]), [])

    def test_top_error_contributors_validates_inputs(self) -> None:
        with self.assertRaises(SloValidationError):
            LabeledError("", 1)
        with self.assertRaises(SloValidationError):
            LabeledError("x", -1)
        with self.assertRaises(SloValidationError):
            top_error_contributors([("x", 1)], limit=0)


class AnomalyDetectionTests(unittest.TestCase):
    def test_stable_daily_ratios_are_not_anomalies(self) -> None:
        results = detect_anomalies(ratio_records([1, 1, 1, 1, 1]))
        self.assertTrue(all(not item.is_anomaly for item in results))
        self.assertEqual(results[-1].z_score, 0.0)

    def test_spike_is_flagged_with_positive_z_score(self) -> None:
        results = detect_anomalies(ratio_records([1, 2, 3, 4, 10]))
        latest = results[-1]
        self.assertTrue(latest.is_anomaly)
        self.assertGreater(latest.z_score, 3.0)  # type: ignore[arg-type]
        self.assertEqual(latest.day, date(2026, 1, 5))

    def test_z_score_matches_trailing_population_statistics(self) -> None:
        results = detect_anomalies(ratio_records([1, 2, 3, 4, 10]))
        trailing = [0.01, 0.02, 0.03, 0.04]
        mean = sum(trailing) / len(trailing)
        std = math.sqrt(sum((value - mean) ** 2 for value in trailing) / len(trailing))
        expected = (0.10 - mean) / std
        self.assertAlmostEqual(results[-1].trailing_mean, mean)  # type: ignore[arg-type]
        self.assertAlmostEqual(results[-1].trailing_std, std)  # type: ignore[arg-type]
        self.assertAlmostEqual(results[-1].z_score, expected)  # type: ignore[arg-type]
        self.assertTrue(results[-1].is_anomaly)

    def test_lookback_limits_trailing_window(self) -> None:
        results = detect_anomalies(ratio_records([1, 2, 3, 4, 10]), lookback=2)
        latest = results[-1]
        self.assertEqual(latest.sample_count, 2)
        self.assertAlmostEqual(latest.trailing_mean, 0.035)  # type: ignore[arg-type]

    def test_min_periods_leaves_insufficient_history_unscored(self) -> None:
        results = detect_anomalies(ratio_records([1, 2, 3, 10]), min_periods=3)
        self.assertIsNone(results[0].z_score)
        self.assertIsNone(results[1].z_score)
        self.assertIsNone(results[2].z_score)
        self.assertFalse(results[2].is_anomaly)
        self.assertIsNotNone(results[3].z_score)

    def test_zero_variance_spike_has_infinite_z_score(self) -> None:
        results = detect_anomalies(ratio_records([1, 1, 1, 5]))
        latest = results[-1]
        self.assertTrue(math.isinf(latest.z_score))  # type: ignore[arg-type]
        self.assertTrue(latest.is_anomaly)

    def test_zero_variance_drop_is_not_a_high_anomaly(self) -> None:
        results = detect_anomalies(ratio_records([5, 5, 5, 0]))
        latest = results[-1]
        self.assertEqual(latest.z_score, -math.inf)
        self.assertFalse(latest.is_anomaly)

    def test_anomaly_days_returns_only_flagged_dates(self) -> None:
        flagged = anomaly_days(ratio_records([1, 1, 1, 5]))
        self.assertEqual(flagged, [date(2026, 1, 4)])

    def test_multiple_records_same_day_are_aggregated_for_anomalies(self) -> None:
        records = [
            DailyRecord(date(2026, 1, 1), 99, 1),
            DailyRecord(date(2026, 1, 2), 99, 1),
            DailyRecord(date(2026, 1, 3), 99, 1),
            DailyRecord(date(2026, 1, 4), 90, 10),
            DailyRecord(date(2026, 1, 4), 90, 10),
        ]
        results = detect_anomalies(records)
        self.assertEqual(len(results), 4)
        self.assertAlmostEqual(results[-1].error_ratio, 0.10)
        self.assertTrue(results[-1].is_anomaly)

    def test_anomaly_detector_validates_parameters(self) -> None:
        records = ratio_records([1, 2, 3])
        for kwargs in (
            {"lookback": 0},
            {"lookback": True},
            {"threshold": 0},
            {"threshold": math.nan},
            {"min_periods": 0},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(SloValidationError):
                    detect_anomalies(records, **kwargs)  # type: ignore[arg-type]


class SloReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.end = BASE + DAY
        self.slo = SloDefinition("checkout", 0.999, DAY)

    def test_build_entry_contains_expected_metrics(self) -> None:
        series = hourly_series(BASE, 24, 9999, 1)
        entry = build_slo_entry(self.slo, series, now=self.end)
        self.assertEqual(entry.name, "checkout")
        self.assertEqual(entry.indicator_type, "availability")
        self.assertEqual(entry.target, 0.999)
        self.assertAlmostEqual(entry.observed, 0.9999)
        self.assertAlmostEqual(entry.good, 239976.0)
        self.assertAlmostEqual(entry.bad, 24.0)
        self.assertAlmostEqual(entry.error_budget_remaining, 0.9)
        self.assertAlmostEqual(entry.budget_remaining_percent, 90.0)
        self.assertAlmostEqual(entry.burn_rates["1h"], 0.1)
        self.assertAlmostEqual(entry.burn_rates["6h"], 0.1)
        self.assertEqual(entry.status, SloStatus.HEALTHY)
        self.assertTrue(entry.compliant)

    def test_entry_status_at_risk_for_high_short_burn(self) -> None:
        series = BucketSeries("1h")
        for index in range(23):
            series.record(BASE + timedelta(hours=index, minutes=30), good=10000, bad=0)
        series.record(BASE + timedelta(hours=23, minutes=30), good=9900, bad=100)
        entry = build_slo_entry(self.slo, series, now=self.end)
        self.assertTrue(entry.compliant)
        self.assertGreaterEqual(entry.burn_rates["1h"], 6.0)
        self.assertEqual(entry.status, SloStatus.AT_RISK)

    def test_entry_status_breached_below_target(self) -> None:
        series = hourly_series(BASE, 24, 990, 10)
        entry = build_slo_entry(self.slo, series, now=self.end)
        self.assertFalse(entry.compliant)
        self.assertLess(entry.error_budget_remaining, 0.0)
        self.assertEqual(entry.status, SloStatus.BREACHED)

    def test_entry_status_at_risk_when_budget_below_half(self) -> None:
        series = hourly_series(BASE, 24, 9994, 6)
        entry = build_slo_entry(self.slo, series, now=self.end)
        self.assertEqual(entry.status, SloStatus.AT_RISK)

    def test_custom_burn_windows_use_duration_labels(self) -> None:
        series = hourly_series(BASE, 24, 9999, 1)
        entry = build_slo_entry(
            self.slo,
            series,
            now=self.end,
            burn_windows=(HOUR, timedelta(hours=3)),
        )
        self.assertEqual(list(entry.burn_rates), ["1h", "3h"])

    def test_build_report_from_sequence(self) -> None:
        series = hourly_series(BASE, 24, 9999, 1)
        report = build_slo_report([(self.slo, series)], now=self.end)
        self.assertIsInstance(report, SloReport)
        self.assertEqual(report.generated_at, self.end)
        self.assertEqual(len(report.entries), 1)
        self.assertEqual(report.entries[0].name, "checkout")

    def test_build_report_from_mapping_and_clock(self) -> None:
        series = hourly_series(BASE, 24, 9999, 1)
        clock = FakeClock(self.end)
        report = build_slo_report({"checkout": (self.slo, series)}, clock=clock)
        self.assertEqual(report.generated_at, self.end)
        self.assertEqual(len(report.entries), 1)

    def test_build_report_rejects_duplicate_names(self) -> None:
        series = hourly_series(BASE, 24, 9999, 1)
        with self.assertRaises(SloValidationError):
            build_slo_report([(self.slo, series), (self.slo, series)], now=self.end)

    def test_markdown_table_contains_headers_and_values(self) -> None:
        series = hourly_series(BASE, 24, 9999, 1)
        report = build_slo_report([(self.slo, series)], now=self.end)
        markdown = render_markdown(report)
        self.assertIn("# SLO Report", markdown)
        self.assertIn("| SLO | Type | Target | Observed | Budget Remaining | Burn 1h | Burn 6h | Status |", markdown)
        self.assertIn("| checkout | availability | 99.900% | 99.990% | 90.0% | 0.10x | 0.10x | HEALTHY |", markdown)
        self.assertEqual(report.to_markdown(), markdown)

    def test_json_dict_contains_required_report_fields(self) -> None:
        series = hourly_series(BASE, 24, 9999, 1)
        report = build_slo_report([(self.slo, series)], now=self.end)
        payload = report.to_dict()
        self.assertEqual(payload["format"], "flowforge.slo.report")
        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["generated_at"], self.end.isoformat())
        slo_payload = payload["slos"][0]
        self.assertEqual(slo_payload["name"], "checkout")
        self.assertEqual(slo_payload["indicator_type"], "availability")
        self.assertEqual(slo_payload["target"], 0.999)
        self.assertAlmostEqual(slo_payload["observed"], 0.9999)
        self.assertAlmostEqual(slo_payload["budget_remaining_percent"], 90.0)
        self.assertAlmostEqual(slo_payload["error_budget_remaining_percent"], 90.0)
        self.assertAlmostEqual(slo_payload["burn_rates"]["1h"], 0.1)
        self.assertAlmostEqual(slo_payload["burn_rates"]["6h"], 0.1)
        self.assertEqual(slo_payload["status"], "HEALTHY")
        self.assertEqual(render_json_dict(report), payload)

    def test_report_to_json_is_parseable(self) -> None:
        series = hourly_series(BASE, 24, 9999, 1)
        report = build_slo_report([(self.slo, series)], now=self.end)
        payload = json.loads(report.to_json())
        self.assertEqual(payload["slos"][0]["status"], "HEALTHY")

    def test_empty_report_renders_header_only_table(self) -> None:
        report = SloReport(generated_at=self.end, entries=())
        self.assertIn("| SLO | Type |", report.to_markdown())
        self.assertEqual(report.to_dict()["slos"], [])

    def test_daily_records_aggregates_series_by_utc_day(self) -> None:
        series = BucketSeries("1h")
        series.record(BASE + HOUR, good=10, bad=1)
        series.record(BASE + DAY + HOUR, good=20, bad=0)
        records = daily_records(series, BASE, BASE + 2 * DAY)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0].day, date(2026, 1, 5))
        self.assertEqual(records[0].good, 10.0)
        self.assertEqual(records[0].bad, 1.0)
        self.assertEqual(records[1].day, date(2026, 1, 6))
        self.assertEqual(records[1].good, 20.0)

    def test_report_entry_accepts_mapping_burn_rates_as_immutable_copy(self) -> None:
        series = hourly_series(BASE, 24, 9999, 1)
        entry = build_slo_entry(self.slo, series, now=self.end)
        self.assertIsInstance(entry, SloReportEntry)
        with self.assertRaises(TypeError):
            entry.burn_rates["1h"] = 99.0  # type: ignore[index]


if __name__ == "__main__":
    unittest.main()

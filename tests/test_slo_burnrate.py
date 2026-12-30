"""Tests for SLO definitions, budgets, burn rates, forecasts, and alerting."""

from __future__ import annotations

import math
import unittest
from datetime import datetime, timedelta, timezone

from flowforge.slo import (
    DEFAULT_ALERT_RULES,
    AlertConfigurationError,
    AlertEvaluator,
    AlertRule,
    AlertSeverity,
    AlertState,
    BucketSeries,
    IndicatorType,
    SloDefinition,
    SloValidationError,
    burn_rate,
    burn_rate_sample,
    compliance,
    default_alert_rules,
    error_budget_remaining,
    forecast_exhaustion,
)


UTC = timezone.utc
BASE = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


class FakeClock:
    """Mutable deterministic clock for evaluator and forecast tests."""

    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        """Return the current fake time."""

        return self.current

    def advance(self, delta: timedelta) -> datetime:
        """Advance and return the fake time."""

        self.current += delta
        return self.current


def minute_series(
    minutes: int,
    good_per_minute: float,
    bad_per_minute: float,
    *,
    end: datetime,
) -> BucketSeries:
    """Build a one-minute bucket series ending at ``end``."""

    series = BucketSeries("1m")
    for index in range(minutes):
        bucket_start = end - timedelta(minutes=minutes - index)
        series.record(bucket_start + timedelta(seconds=30), good=good_per_minute, bad=bad_per_minute)
    return series


class SloDefinitionTests(unittest.TestCase):
    def test_definition_defaults_and_properties(self) -> None:
        slo = SloDefinition("checkout-availability", 0.999)
        self.assertEqual(slo.window, timedelta(days=30))
        self.assertEqual(slo.indicator_type, IndicatorType.AVAILABILITY)
        self.assertAlmostEqual(slo.allowed_error_ratio, 0.001)
        self.assertEqual(slo.to_dict()["target"], 0.999)

    def test_definition_accepts_latency_and_string_indicator(self) -> None:
        slo = SloDefinition(
            "checkout-latency",
            0.99,
            timedelta(days=7),
            indicator_type="latency",
        )
        self.assertEqual(slo.indicator_type, IndicatorType.LATENCY)
        self.assertEqual(slo.window, timedelta(days=7))

    def test_definition_rejects_invalid_names(self) -> None:
        for name in ("", "  ", "bad\nname", None, 42):
            with self.subTest(name=name):
                with self.assertRaises(SloValidationError):
                    SloDefinition(name, 0.999)  # type: ignore[arg-type]

    def test_definition_rejects_invalid_targets(self) -> None:
        for target in (0.0, -0.1, 1.0, 1.1, math.nan, math.inf, True):
            with self.subTest(target=target):
                with self.assertRaises(SloValidationError):
                    SloDefinition("api", target)  # type: ignore[arg-type]

    def test_definition_rejects_invalid_windows(self) -> None:
        for window in (timedelta(0), timedelta(seconds=-1), 60):
            with self.subTest(window=window):
                with self.assertRaises(SloValidationError):
                    SloDefinition("api", 0.999, window)  # type: ignore[arg-type]

    def test_definition_rejects_invalid_indicator(self) -> None:
        with self.assertRaises(SloValidationError):
            SloDefinition("api", 0.999, indicator_type="throughput")  # type: ignore[arg-type]

    def test_definition_is_immutable(self) -> None:
        slo = SloDefinition("api", 0.999)
        with self.assertRaises(AttributeError):
            slo.target = 0.9  # type: ignore[misc]


class ErrorBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.slo = SloDefinition("api", 0.999, timedelta(days=30))

    def test_budget_half_remaining(self) -> None:
        budget = error_budget_remaining(self.slo, 9995, 5)
        self.assertAlmostEqual(budget.fraction_remaining, 0.5)
        self.assertAlmostEqual(budget.absolute_remaining, 5.0)
        self.assertAlmostEqual(budget.allowed_errors, 10.0)
        self.assertFalse(budget.exhausted)

    def test_budget_full_when_no_errors(self) -> None:
        budget = error_budget_remaining(self.slo, 10000, 0)
        self.assertEqual(budget.fraction_remaining, 1.0)
        self.assertEqual(budget.absolute_remaining, 10.0)
        self.assertFalse(budget.exhausted)

    def test_budget_exhausted_at_exact_allowed_errors(self) -> None:
        budget = error_budget_remaining(self.slo, 9990, 10)
        self.assertAlmostEqual(budget.fraction_remaining, 0.0)
        self.assertEqual(budget.absolute_remaining, 0.0)
        self.assertTrue(budget.exhausted)

    def test_budget_overdrawn_reports_negative_remaining(self) -> None:
        budget = error_budget_remaining(self.slo, 9985, 15)
        self.assertAlmostEqual(budget.fraction_remaining, -0.5)
        self.assertAlmostEqual(budget.absolute_remaining, -5.0)
        self.assertTrue(budget.exhausted)

    def test_budget_zero_traffic_is_unused_not_exhausted(self) -> None:
        budget = error_budget_remaining(self.slo, 0, 0)
        self.assertEqual(budget.fraction_remaining, 1.0)
        self.assertEqual(budget.absolute_remaining, 0.0)
        self.assertFalse(budget.exhausted)

    def test_budget_remaining_percent_and_serialization(self) -> None:
        budget = error_budget_remaining(self.slo, 9995, 5)
        self.assertAlmostEqual(budget.remaining_percent, 50.0)
        payload = budget.to_dict()
        self.assertEqual(payload["fraction_remaining"], budget.fraction_remaining)
        self.assertEqual(payload["exhausted"], False)

    def test_budget_rejects_invalid_counts(self) -> None:
        for good, bad in ((-1, 0), (0, -1), (math.nan, 0), (0, math.inf)):
            with self.subTest(good=good, bad=bad):
                with self.assertRaises(SloValidationError):
                    error_budget_remaining(self.slo, good, bad)


class BurnRateMathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.slo = SloDefinition("api", 0.999, timedelta(days=30))

    def test_burn_rate_one_at_exact_budget_rate(self) -> None:
        self.assertAlmostEqual(burn_rate(self.slo, 999, 1), 1.0)

    def test_burn_rate_page_threshold_math(self) -> None:
        self.assertAlmostEqual(burn_rate(self.slo, 9856, 144), 14.4)
        self.assertAlmostEqual(burn_rate(self.slo, 994, 6), 6.0)

    def test_burn_rate_zero_errors(self) -> None:
        self.assertEqual(burn_rate(self.slo, 10000, 0), 0.0)

    def test_burn_rate_zero_traffic(self) -> None:
        self.assertEqual(burn_rate(self.slo, 0, 0), 0.0)

    def test_burn_rate_from_series_over_window(self) -> None:
        series = minute_series(60, 980, 20, end=BASE + HOUR)
        self.assertAlmostEqual(burn_rate(self.slo, series, window=HOUR, now=BASE + HOUR), 20.0)

    def test_burn_rate_series_uses_injected_clock(self) -> None:
        clock = FakeClock(BASE + HOUR)
        series = minute_series(60, 980, 20, end=clock.now())
        self.assertAlmostEqual(burn_rate(self.slo, series, window=HOUR, clock=clock), 20.0)

    def test_burn_rate_sample_contains_window_details(self) -> None:
        end = BASE + HOUR
        series = minute_series(60, 9995, 5, end=end)
        sample = burn_rate_sample(self.slo, series, window=HOUR, now=end)
        self.assertEqual(sample.start, BASE)
        self.assertEqual(sample.end, end)
        self.assertEqual(sample.good, 599700.0)
        self.assertEqual(sample.bad, 300.0)
        self.assertAlmostEqual(sample.total, 600000.0)
        self.assertAlmostEqual(sample.observed, 0.9995)
        self.assertAlmostEqual(sample.burn_rate, 0.5)

    def test_burn_rate_rejects_invalid_counts_or_window(self) -> None:
        with self.assertRaises(SloValidationError):
            burn_rate(self.slo, 10, -1)
        with self.assertRaises(SloValidationError):
            burn_rate(self.slo, minute_series(1, 1, 0, end=BASE), window=timedelta(0), now=BASE)


class ComplianceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.slo = SloDefinition("api", 0.999, HOUR)

    def test_compliance_meets_target_exactly(self) -> None:
        result = compliance(self.slo, 999, 1, now=BASE + HOUR)
        self.assertTrue(result.compliant)
        self.assertAlmostEqual(result.observed, 0.999)
        self.assertAlmostEqual(result.error_budget.fraction_remaining, 0.0)
        self.assertAlmostEqual(result.burn_rate, 1.0)

    def test_compliance_breached_below_target(self) -> None:
        result = compliance(self.slo, 998, 2, now=BASE + HOUR)
        self.assertFalse(result.compliant)
        self.assertAlmostEqual(result.observed, 0.998)
        self.assertTrue(result.error_budget.exhausted)

    def test_compliance_from_series_window(self) -> None:
        end = BASE + HOUR
        series = minute_series(60, 9995, 5, end=end)
        result = compliance(self.slo, series, now=end)
        self.assertEqual(result.start, BASE)
        self.assertEqual(result.end, end)
        self.assertTrue(result.compliant)
        self.assertAlmostEqual(result.observed, 0.9995)
        self.assertAlmostEqual(result.burn_rate, 0.5)

    def test_compliance_with_no_data_is_vacuously_compliant(self) -> None:
        result = compliance(self.slo, 0, 0, now=BASE + HOUR)
        self.assertTrue(result.compliant)
        self.assertEqual(result.observed, 1.0)
        self.assertEqual(result.error_budget.fraction_remaining, 1.0)
        self.assertEqual(result.burn_rate, 0.0)


class ForecastTests(unittest.TestCase):
    def setUp(self) -> None:
        self.slo = SloDefinition("api", 0.999, timedelta(days=30))

    def test_forecast_at_sustainable_rate_uses_full_window(self) -> None:
        forecast = forecast_exhaustion(self.slo, 1.0, 1.0, now=BASE)
        self.assertEqual(forecast.time_to_exhaustion, timedelta(days=30))
        self.assertEqual(forecast.exhausted_at, BASE + timedelta(days=30))
        self.assertFalse(forecast.already_exhausted)

    def test_forecast_linear_projection_at_high_burn(self) -> None:
        forecast = forecast_exhaustion(self.slo, 0.5, 14.4, now=BASE)
        self.assertEqual(forecast.time_to_exhaustion, timedelta(hours=25))
        self.assertEqual(forecast.exhausted_at, BASE + timedelta(hours=25))
        self.assertEqual(forecast.projected_date, (BASE + timedelta(hours=25)).date())

    def test_forecast_zero_burn_never_exhausts(self) -> None:
        forecast = forecast_exhaustion(self.slo, 0.5, 0.0, now=BASE)
        self.assertIsNone(forecast.time_to_exhaustion)
        self.assertIsNone(forecast.exhausted_at)
        self.assertFalse(forecast.already_exhausted)

    def test_forecast_already_exhausted(self) -> None:
        forecast = forecast_exhaustion(self.slo, 0.0, 2.0, now=BASE)
        self.assertTrue(forecast.already_exhausted)
        self.assertEqual(forecast.time_to_exhaustion, timedelta(0))
        self.assertEqual(forecast.exhausted_at, BASE)

    def test_forecast_from_series(self) -> None:
        short_slo = SloDefinition("api", 0.999, HOUR)
        end = BASE + HOUR
        series = minute_series(60, 9995, 5, end=end)
        forecast = forecast_exhaustion(
            short_slo,
            series,
            now=end,
            burn_window=HOUR,
            window=HOUR,
        )
        self.assertAlmostEqual(forecast.remaining_fraction, 0.5)
        self.assertAlmostEqual(forecast.burn_rate, 0.5)
        self.assertEqual(forecast.time_to_exhaustion, HOUR)
        self.assertEqual(forecast.exhausted_at, end + HOUR)

    def test_forecast_validates_inputs(self) -> None:
        for remaining, rate in ((math.nan, 1.0), (0.5, -1.0), (0.5, math.inf)):
            with self.subTest(remaining=remaining, rate=rate):
                with self.assertRaises(SloValidationError):
                    forecast_exhaustion(self.slo, remaining, rate, now=BASE)
        with self.assertRaises(SloValidationError):
            forecast_exhaustion(self.slo, 0.5, None, now=BASE)  # type: ignore[arg-type]


class AlertRuleTests(unittest.TestCase):
    def test_default_rules_match_workbook_patterns(self) -> None:
        rules = default_alert_rules()
        self.assertEqual(rules, DEFAULT_ALERT_RULES)
        page = next(rule for rule in rules if rule.severity is AlertSeverity.PAGE)
        self.assertEqual(page.threshold, 14.4)
        self.assertEqual(page.long_window, HOUR)
        self.assertEqual(page.short_window, timedelta(minutes=5))
        ticket = next(rule for rule in rules if rule.threshold == 6.0)
        self.assertEqual(ticket.severity, AlertSeverity.TICKET)
        self.assertEqual(ticket.long_window, timedelta(hours=6))
        self.assertEqual(ticket.short_window, timedelta(minutes=30))
        self.assertTrue(any(rule.long_window == timedelta(days=3) for rule in rules))

    def test_rule_normalizes_severity_and_is_immutable(self) -> None:
        rule = AlertRule(
            "custom",
            "page",
            3.0,
            timedelta(hours=2),
            timedelta(minutes=10),
            resolve_evaluations=2,
        )
        self.assertEqual(rule.severity, AlertSeverity.PAGE)
        self.assertEqual(rule.resolve_evaluations, 2)
        with self.assertRaises(AttributeError):
            rule.threshold = 9.0  # type: ignore[misc]

    def test_rule_rejects_invalid_configuration(self) -> None:
        cases = (
            ("", AlertSeverity.PAGE, 2.0, HOUR, timedelta(minutes=5), 3),
            ("x", "critical", 2.0, HOUR, timedelta(minutes=5), 3),
            ("x", AlertSeverity.PAGE, 0.0, HOUR, timedelta(minutes=5), 3),
            ("x", AlertSeverity.PAGE, 2.0, timedelta(0), timedelta(minutes=5), 3),
            ("x", AlertSeverity.PAGE, 2.0, HOUR, timedelta(hours=2), 3),
            ("x", AlertSeverity.PAGE, 2.0, HOUR, timedelta(minutes=5), 0),
            ("x", AlertSeverity.PAGE, math.inf, HOUR, timedelta(minutes=5), 3),
        )
        for name, severity, threshold, long_window, short_window, resolve in cases:
            with self.subTest(name=name, severity=severity, threshold=threshold):
                with self.assertRaises(SloValidationError):
                    AlertRule(
                        name,
                        severity,  # type: ignore[arg-type]
                        threshold,
                        long_window,
                        short_window,
                        resolve_evaluations=resolve,
                    )


class AlertEvaluatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.slo = SloDefinition("checkout", 0.999, timedelta(days=30))
        self.end = BASE + HOUR

    def page_rule(self, resolve_evaluations: int = 3) -> AlertRule:
        return AlertRule(
            "page-fast-burn",
            AlertSeverity.PAGE,
            14.4,
            HOUR,
            timedelta(minutes=5),
            resolve_evaluations=resolve_evaluations,
        )

    def test_no_burn_returns_resolved_rules(self) -> None:
        series = minute_series(60, 1000, 0, end=self.end)
        evaluator = AlertEvaluator(self.slo, series, rules=(self.page_rule(),))
        alerts = evaluator.evaluate(self.end)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].state, AlertState.RESOLVED)
        self.assertFalse(alerts[0].firing)
        self.assertTrue(alerts[0].resolved)

    def test_page_rule_fires_when_both_windows_exceed_threshold(self) -> None:
        series = minute_series(60, 980, 20, end=self.end)
        evaluator = AlertEvaluator(self.slo, series, rules=(self.page_rule(),))
        alert = evaluator.evaluate(self.end)[0]
        self.assertEqual(alert.severity, AlertSeverity.PAGE)
        self.assertEqual(alert.state, AlertState.FIRING)
        self.assertTrue(alert.firing)
        self.assertAlmostEqual(alert.long_burn_rate, 20.0)
        self.assertAlmostEqual(alert.short_burn_rate, 20.0)
        self.assertEqual(alert.fired_at, self.end)

    def test_page_rule_does_not_fire_when_short_window_is_healthy(self) -> None:
        series = BucketSeries("1m")
        for index in range(60):
            start = self.end - timedelta(minutes=60 - index)
            if index < 55:
                series.record(start + timedelta(seconds=30), good=980, bad=20)
            else:
                series.record(start + timedelta(seconds=30), good=1000, bad=0)
        evaluator = AlertEvaluator(self.slo, series, rules=(self.page_rule(),))
        alert = evaluator.evaluate(self.end)[0]
        self.assertGreaterEqual(alert.long_burn_rate, 14.4)
        self.assertEqual(alert.short_burn_rate, 0.0)
        self.assertEqual(alert.state, AlertState.RESOLVED)

    def test_page_rule_does_not_fire_when_long_window_is_healthy(self) -> None:
        series = BucketSeries("1m")
        for index in range(60):
            start = self.end - timedelta(minutes=60 - index)
            if index < 55:
                series.record(start + timedelta(seconds=30), good=1000, bad=0)
            else:
                series.record(start + timedelta(seconds=30), good=980, bad=20)
        evaluator = AlertEvaluator(self.slo, series, rules=(self.page_rule(),))
        alert = evaluator.evaluate(self.end)[0]
        self.assertLess(alert.long_burn_rate, 14.4)
        self.assertAlmostEqual(alert.short_burn_rate, 20.0)
        self.assertEqual(alert.state, AlertState.RESOLVED)

    def test_ticket_rule_fires_at_six_x_burn(self) -> None:
        series = minute_series(60, 990, 10, end=self.end)
        evaluator = AlertEvaluator(self.slo, series)
        alerts = evaluator.evaluate(self.end)
        ticket = next(alert for alert in alerts if alert.rule_name == "ticket-medium-burn")
        page = next(alert for alert in alerts if alert.rule_name == "page-fast-burn")
        self.assertEqual(ticket.severity, AlertSeverity.TICKET)
        self.assertEqual(ticket.state, AlertState.FIRING)
        self.assertEqual(page.state, AlertState.RESOLVED)

    def test_resolve_requires_n_below_threshold_evaluations(self) -> None:
        high = minute_series(60, 980, 20, end=self.end)
        evaluator = AlertEvaluator(self.slo, high, rules=(self.page_rule(3),))
        self.assertEqual(evaluator.evaluate(self.end)[0].state, AlertState.FIRING)
        high.clear()
        high.record(self.end - timedelta(seconds=30), good=1000, bad=0)
        first = evaluator.evaluate(self.end)[0]
        second = evaluator.evaluate(self.end)[0]
        third = evaluator.evaluate(self.end)[0]
        self.assertEqual(first.state, AlertState.FIRING)
        self.assertEqual(first.consecutive_below_threshold, 1)
        self.assertEqual(second.state, AlertState.FIRING)
        self.assertEqual(second.consecutive_below_threshold, 2)
        self.assertEqual(third.state, AlertState.RESOLVED)
        self.assertEqual(third.consecutive_below_threshold, 3)
        self.assertEqual(third.resolved_at, self.end)

    def test_recovery_resets_below_threshold_counter(self) -> None:
        series = minute_series(60, 980, 20, end=self.end)
        evaluator = AlertEvaluator(self.slo, series, rules=(self.page_rule(3),))
        evaluator.evaluate(self.end)
        series.clear()
        series.record(self.end - timedelta(seconds=30), good=1000, bad=0)
        self.assertEqual(evaluator.evaluate(self.end)[0].consecutive_below_threshold, 1)
        series.clear()
        for index in range(60):
            start = self.end - timedelta(minutes=60 - index)
            series.record(start + timedelta(seconds=30), good=980, bad=20)
        recovered = evaluator.evaluate(self.end)[0]
        self.assertEqual(recovered.state, AlertState.FIRING)
        self.assertEqual(recovered.consecutive_below_threshold, 0)
        series.clear()
        series.record(self.end - timedelta(seconds=30), good=1000, bad=0)
        self.assertEqual(evaluator.evaluate(self.end)[0].consecutive_below_threshold, 1)
        self.assertEqual(evaluator.evaluate(self.end)[0].consecutive_below_threshold, 2)

    def test_exact_threshold_fires(self) -> None:
        series = minute_series(60, 9856, 144, end=self.end)
        evaluator = AlertEvaluator(self.slo, series, rules=(self.page_rule(),))
        alert = evaluator.evaluate(self.end)[0]
        self.assertEqual(alert.state, AlertState.FIRING)

    def test_evaluate_uses_injected_clock(self) -> None:
        clock = FakeClock(self.end)
        series = minute_series(60, 980, 20, end=self.end)
        evaluator = AlertEvaluator(self.slo, series, rules=(self.page_rule(),), clock=clock)
        alert = evaluator.evaluate()[0]
        self.assertEqual(alert.evaluated_at, self.end)
        self.assertEqual(alert.state, AlertState.FIRING)

    def test_firing_alerts_filters_active_rules(self) -> None:
        series = minute_series(60, 990, 10, end=self.end)
        evaluator = AlertEvaluator(self.slo, series)
        firing = evaluator.firing_alerts(self.end)
        self.assertEqual(len(firing), 2)
        self.assertTrue(all(alert.state == AlertState.FIRING for alert in firing))
        self.assertTrue(all(alert.severity == AlertSeverity.TICKET for alert in firing))

    def test_custom_rules_and_override_resolution_count(self) -> None:
        series = minute_series(60, 1000, 10, end=self.end)
        rule = AlertRule(
            "custom-ticket",
            AlertSeverity.TICKET,
            5.0,
            HOUR,
            timedelta(minutes=5),
            resolve_evaluations=5,
        )
        evaluator = AlertEvaluator(self.slo, series, rules=(rule,), resolve_evaluations=2)
        self.assertEqual(evaluator.evaluate(self.end)[0].state, AlertState.FIRING)
        series.clear()
        series.record(self.end - timedelta(seconds=30), good=1000, bad=0)
        self.assertEqual(evaluator.evaluate(self.end)[0].state, AlertState.FIRING)
        self.assertEqual(evaluator.evaluate(self.end)[0].state, AlertState.RESOLVED)

    def test_evaluator_rejects_duplicate_rule_names(self) -> None:
        rule = self.page_rule()
        series = minute_series(1, 1, 0, end=self.end)
        with self.assertRaises(AlertConfigurationError):
            AlertEvaluator(self.slo, series, rules=(rule, rule))

    def test_evaluator_reset_clears_firing_state(self) -> None:
        series = minute_series(60, 980, 20, end=self.end)
        evaluator = AlertEvaluator(self.slo, series, rules=(self.page_rule(),))
        self.assertEqual(evaluator.evaluate(self.end)[0].state, AlertState.FIRING)
        evaluator.reset()
        series.clear()
        series.record(self.end - timedelta(seconds=30), good=1000, bad=0)
        self.assertEqual(evaluator.evaluate(self.end)[0].state, AlertState.RESOLVED)


if __name__ == "__main__":
    unittest.main()

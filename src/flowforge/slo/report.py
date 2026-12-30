"""SLO report rendering and public summary re-exports."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any

from ._summary import (
    AnomalyResult,
    DailyRecord,
    ErrorContributor,
    LabeledError,
    WeeklySummary,
    aggregate_weekly,
    anomaly_days,
    detect_anomalies,
    format_duration,
    group_error_contributors,
    summarize_weekly,
    top_error_contributors,
    top_errors,
    weekly_summaries,
    weekly_summary,
)
from ._support import ClockLike, coerce_timestamp, resolve_clock
from .burnrate import SloDefinition, SloStatus, burn_rate, compliance
from .errors import SloValidationError
from .windows import BucketSeries, PartialBucketPolicy, TimeWindow


AT_RISK_BUDGET_FRACTION = 0.5
AT_RISK_BURN_RATE = 6.0


def _coerce_duration(value: object, *, field_name: str) -> timedelta:
    if not isinstance(value, timedelta) or value <= timedelta(0):
        raise SloValidationError(
            f"{field_name} must be a positive timedelta",
            details={"field": field_name, "value": repr(value)},
        )
    return value


def _resolve_now(now: datetime | float | int | None, clock: ClockLike | None) -> datetime:
    return resolve_clock(clock)() if now is None else coerce_timestamp(now, field_name="now")


@dataclass(frozen=True, slots=True)
class SloReportEntry:
    """One SLO row in a markdown or JSON compliance report."""

    name: str
    indicator_type: str
    target: float
    observed: float
    good: float
    bad: float
    total: float
    error_budget_remaining: float
    budget_remaining_percent: float
    burn_rates: Mapping[str, float]
    status: SloStatus
    window_start: datetime
    window_end: datetime
    compliant: bool

    def __post_init__(self) -> None:
        if not isinstance(self.burn_rates, Mapping):
            raise SloValidationError("burn_rates must be a mapping")
        rates = {str(label): float(value) for label, value in self.burn_rates.items()}
        object.__setattr__(self, "burn_rates", MappingProxyType(rates))

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible report row."""
        return {
            "name": self.name,
            "indicator_type": self.indicator_type,
            "target": self.target,
            "observed": self.observed,
            "good": self.good,
            "bad": self.bad,
            "total": self.total,
            "error_budget_remaining": self.error_budget_remaining,
            "error_budget_remaining_percent": self.budget_remaining_percent,
            "budget_remaining_percent": self.budget_remaining_percent,
            "burn_rates": dict(self.burn_rates),
            "status": self.status.value,
            "window_start": self.window_start.isoformat(),
            "window_end": self.window_end.isoformat(),
            "compliant": self.compliant,
        }


def _classify_status(
    observed: float,
    target: float,
    budget_remaining: float,
    burn_rates: Mapping[str, float],
) -> SloStatus:
    if observed < target or budget_remaining < 0:
        return SloStatus.BREACHED
    if budget_remaining <= AT_RISK_BUDGET_FRACTION or any(
        rate >= AT_RISK_BURN_RATE for rate in burn_rates.values()
    ):
        return SloStatus.AT_RISK
    return SloStatus.HEALTHY


def build_slo_entry(
    slo: SloDefinition,
    series: BucketSeries,
    *,
    now: datetime | float | int | None = None,
    clock: ClockLike | None = None,
    window: timedelta | None = None,
    burn_windows: Sequence[timedelta] = (timedelta(hours=1), timedelta(hours=6)),
) -> SloReportEntry:
    """Build one report row from an SLO definition and bucket series."""
    if not isinstance(slo, SloDefinition) or not isinstance(series, BucketSeries):
        raise SloValidationError("build_slo_entry requires SloDefinition and BucketSeries")
    end = _resolve_now(now, clock)
    span = _coerce_duration(window if window is not None else slo.window, field_name="window")
    result = compliance(slo, series, start=end - span, end=end)
    rates: dict[str, float] = {}
    for item in burn_windows:
        duration = _coerce_duration(item, field_name="burn_window")
        label = format_duration(duration)
        if label in rates:
            raise SloValidationError(f"duplicate burn window label {label!r}")
        rates[label] = burn_rate(slo, series, window=duration, now=end)
    budget_remaining = result.error_budget.fraction_remaining
    return SloReportEntry(
        name=slo.name,
        indicator_type=slo.indicator_type.value,
        target=slo.target,
        observed=result.observed,
        good=result.good,
        bad=result.bad,
        total=result.total,
        error_budget_remaining=budget_remaining,
        budget_remaining_percent=budget_remaining * 100.0,
        burn_rates=rates,
        status=_classify_status(result.observed, slo.target, budget_remaining, rates),
        window_start=result.start or end - span,
        window_end=result.end or end,
        compliant=result.compliant,
    )


@dataclass(frozen=True, slots=True)
class SloReport:
    """Collection of SLO report rows with markdown and JSON renderers."""

    generated_at: datetime
    entries: tuple[SloReportEntry, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "generated_at", coerce_timestamp(self.generated_at, field_name="generated_at"))
        entries = tuple(self.entries)
        if any(not isinstance(entry, SloReportEntry) for entry in entries):
            raise SloValidationError("entries must contain SloReportEntry instances")
        object.__setattr__(self, "entries", entries)

    def __len__(self) -> int:
        return len(self.entries)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible report dictionary."""
        return {
            "format": "flowforge.slo.report",
            "version": 1,
            "generated_at": self.generated_at.isoformat(),
            "slos": [entry.to_dict() for entry in self.entries],
        }

    def to_markdown(self) -> str:
        """Render the report as a markdown table."""
        return render_markdown(self)

    def to_json(self, *, indent: int | None = 2) -> str:
        """Render the report dictionary as JSON text."""
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)


def build_slo_report(
    items: (
        Sequence[tuple[SloDefinition, BucketSeries]]
        | Mapping[str, tuple[SloDefinition, BucketSeries]]
        | Mapping[SloDefinition, BucketSeries]
    ),
    *,
    now: datetime | float | int | None = None,
    clock: ClockLike | None = None,
    burn_windows: Sequence[timedelta] = (timedelta(hours=1), timedelta(hours=6)),
) -> SloReport:
    """Build a multi-SLO report from definitions paired with bucket series."""
    pairs: list[tuple[SloDefinition, BucketSeries]] = []
    if isinstance(items, Mapping):
        for key, value in items.items():
            if isinstance(value, BucketSeries) and isinstance(key, SloDefinition):
                pairs.append((key, value))
            elif isinstance(value, (tuple, list)) and len(value) == 2:
                pairs.append((value[0], value[1]))
            else:
                raise SloValidationError("report mapping values must pair an SLO and BucketSeries")
    else:
        for item in items:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise SloValidationError("report items must be (SloDefinition, BucketSeries) pairs")
            pairs.append((item[0], item[1]))
    generated_at = _resolve_now(now, clock)
    entries: list[SloReportEntry] = []
    names: set[str] = set()
    for slo, series in pairs:
        if not isinstance(slo, SloDefinition) or not isinstance(series, BucketSeries):
            raise SloValidationError("report items must pair an SloDefinition and BucketSeries")
        if slo.name in names:
            raise SloValidationError(
                f"duplicate SLO name {slo.name!r} in report",
                details={"name": slo.name},
            )
        names.add(slo.name)
        entries.append(build_slo_entry(slo, series, now=generated_at, burn_windows=burn_windows))
    return SloReport(generated_at=generated_at, entries=tuple(entries))


def _escape_markdown(value: str) -> str:
    return value.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def render_markdown(report: SloReport) -> str:
    """Render an :class:`SloReport` as a markdown table."""
    if not isinstance(report, SloReport):
        raise SloValidationError("render_markdown requires an SloReport")
    burn_labels: list[str] = []
    for entry in report.entries:
        for label in entry.burn_rates:
            if label not in burn_labels:
                burn_labels.append(label)
    headers = ["SLO", "Type", "Target", "Observed", "Budget Remaining"]
    headers.extend(f"Burn {label}" for label in burn_labels)
    headers.append("Status")
    alignments = ["---", "---", "---:", "---:", "---:"] + ["---:"] * len(burn_labels) + ["---"]
    lines = [
        "# SLO Report",
        "",
        f"Generated at {report.generated_at.isoformat()}",
        "",
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(alignments) + " |",
    ]
    for entry in report.entries:
        row = [
            _escape_markdown(entry.name),
            _escape_markdown(entry.indicator_type),
            f"{entry.target * 100.0:.3f}%",
            f"{entry.observed * 100.0:.3f}%",
            f"{entry.budget_remaining_percent:.1f}%",
        ]
        row.extend(f"{entry.burn_rates.get(label, 0.0):.2f}x" for label in burn_labels)
        row.append(entry.status.value)
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines) + "\n"


def render_json_dict(report: SloReport) -> dict[str, Any]:
    """Return an :class:`SloReport` as a JSON-compatible dictionary."""
    if not isinstance(report, SloReport):
        raise SloValidationError("render_json_dict requires an SloReport")
    return report.to_dict()


report_to_dict = render_json_dict


def daily_records(
    series: BucketSeries,
    start: datetime | float | int,
    end: datetime | float | int,
    *,
    partial: PartialBucketPolicy | str = PartialBucketPolicy.PRORATE,
) -> list[DailyRecord]:
    """Split a series query into UTC calendar-day records."""
    if not isinstance(series, BucketSeries):
        raise SloValidationError("daily_records requires a BucketSeries")
    window = TimeWindow(coerce_timestamp(start), coerce_timestamp(end))
    records: list[DailyRecord] = []
    cursor = window.start
    while cursor < window.end:
        next_midnight = cursor.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        day_end = min(next_midnight, window.end)
        stats = series.query(cursor, day_end, partial=partial)
        records.append(DailyRecord(cursor.date(), stats.good, stats.bad))
        cursor = day_end
    return records


__all__ = [
    "AT_RISK_BUDGET_FRACTION",
    "AT_RISK_BURN_RATE",
    "AnomalyResult",
    "DailyRecord",
    "ErrorContributor",
    "LabeledError",
    "SloReport",
    "SloReportEntry",
    "WeeklySummary",
    "aggregate_weekly",
    "anomaly_days",
    "build_slo_entry",
    "build_slo_report",
    "daily_records",
    "detect_anomalies",
    "format_duration",
    "group_error_contributors",
    "render_json_dict",
    "render_markdown",
    "report_to_dict",
    "summarize_weekly",
    "top_error_contributors",
    "top_errors",
    "weekly_summaries",
    "weekly_summary",
]

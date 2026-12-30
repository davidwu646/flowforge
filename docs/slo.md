# FlowForge SLO Metrics and Burn-Rate Alerting

`flowforge.slo` is the dependency-free SLO package for FlowForge v0.7. It
provides UTC time windows, epoch-aligned counter buckets, cumulative histograms,
reset-aware monotonic counters, error budgets, multiwindow burn-rate alerts,
budget forecasts, and markdown/JSON reporting. All components use only the
Python 3.12 standard library and accept an injectable clock and explicit `now`
arguments for deterministic evaluation.

## Package Layout

| Module | Responsibility |
| --- | --- |
| `errors.py` | Structured `FlowForgeError` subclasses and stable error codes |
| `windows.py` | `TimeWindow`, rolling windows, `BucketSeries`, queries, pruning, and merging |
| `metrics.py` | `HistogramBuckets` percentile estimation and `MonotonicCounterSeries` |
| `burnrate.py` | `SloDefinition`, budgets, forecasts, multiwindow rules, and `AlertEvaluator` |
| `report.py` | Markdown/JSON SLO reports, weekly summaries, contributors, and anomalies |
| `_core.py` | Internal implementation of SLO calculations re-exported by `burnrate.py` |
| `_summary.py` | Internal implementation of daily/weekly rollups and anomaly detection |
| `_support.py` | Shared clock, timestamp, duration, and numeric validation helpers |
| `__init__.py` | Stable public package exports |

Every public symbol described below can be imported directly from
`flowforge.slo`.

## Time Windows and Bucket Series

`TimeWindow(start, end)` represents a half-open UTC interval `[start, end)`.
Datetimes are normalized to timezone-aware UTC; naive datetimes are interpreted
as UTC. The constructor rejects `end <= start`. `duration` and
`duration_seconds` expose the span, `timestamp in window` respects the
end-exclusive boundary, and `overlaps()` / `intersection()` compose windows.

`rolling_windows(window, count, *, end=None, step=None, clock=None)` returns
`count` windows in chronological order, oldest first. The newest window ends at
`end` (or the clock time). `step` defaults to `window`, producing contiguous
windows; a smaller step produces overlapping windows. `TimeWindow.rolling()`
and `TimeWindow.latest()` provide the same behavior on the class.

`BucketSeries` stores good and bad counters keyed by epoch-aligned UTC buckets.
Supported resolutions are `1m`, `5m`, and `1h` (`BucketSize`, strings, and
equivalent timedeltas are accepted). For example, a timestamp of `00:01:30`
with bucket size `1m` is stored in `[00:01:00, 00:02:00)`.

```python
series = BucketSeries("1m", retention=timedelta(days=31), clock=clock)
series.record(observed_at, good=995, bad=5)
series.record(observed_at, value=10)  # shorthand for good += 10
```

`record()` accepts positional or keyword `good`/`bad` counts. Counts must be
finite and non-negative. `value=` is shorthand for a generic good increment and
cannot be mixed with `good`/`bad` in the same call. `record()` without a
timestamp uses the injected clock. Timestamps may also be Unix epoch seconds.

### Arbitrary Queries and Partial Buckets

`query(start, end, partial=...)`, `sum()`, `good_sum()`, `bad_sum()`, `rate()`,
and `error_ratio()` aggregate any half-open `[start, end)` interval, even when
the boundaries do not align to bucket edges. A `TimeWindow` object may be passed
as the first argument. `rate()` is total events per second over the requested
interval. `error_ratio()` is `bad / (good + bad)`, or `0.0` when the interval has
no events.

Only bucket totals are retained, so the exact event timestamps inside a bucket
are unavailable. Edge buckets that only partly overlap the query can be handled
in three documented ways:

| Policy | Behavior |
| --- | --- |
| `prorate` (default) | Multiply a bucket's counts by `overlap_seconds / bucket_seconds`. This assumes events are uniformly distributed within the bucket. |
| `include` | Include the full count of every bucket that overlaps the query. |
| `exclude` | Include only buckets wholly contained in `[start, end)`. |

Queries never mutate the series and always use half-open bounds. A bucket that
ends exactly at the query start, or starts exactly at the query end, does not
contribute.

### Retention Pruning and Merging

`BucketSeries` accepts an optional positive `retention` timedelta. `prune()` has
two explicit modes:

- `prune(now=...)`: compute `cutoff = now - retention`; `now` defaults to the
  injected clock when omitted.
- `prune(before=cutoff)`: prune using an explicit cutoff without requiring
  retention.

Buckets whose end is at or before the cutoff are deleted. A bucket that merely
overlaps the cutoff is retained so prorated queries at the retention boundary
remain possible. Passing both `now` and `before` is rejected. Set
`auto_prune=True` on the constructor to run pruning after every `record()`.

`BucketSeries.merge(other)` and `merge_series(left, right)` add aligned buckets
from two series with the same resolution. The default returns a new series and
leaves both inputs unchanged; `merge(other, in_place=True)` updates the
receiver. If both series have retention, the merged series keeps the longer
period; otherwise retention is unbounded. `BucketSeries` is an in-memory
aggregator; callers that share one instance across threads should provide their
own synchronization.

## Histograms and Monotonic Counters

### Histogram Percentile Estimation

`HistogramBuckets(bounds)` tracks cumulative counts for strictly increasing,
finite, non-negative inclusive upper bounds. An observed value is assigned to
the first bound greater than or equal to it; values above the last bound belong
to the implicit `+Inf` bucket.

`percentile(q)` accepts `q` in `[0, 1]` and uses linear interpolation within the
bucket containing rank `q * count`:

```text
estimate = lower_bound + (upper_bound - lower_bound) * fraction
fraction = (target_rank - previous_cumulative_count) / bucket_count
```

For the implicit `+Inf` bucket, the last finite bucket width is reused to
produce a finite estimate. `p50()`, `p90()`, `p95()`, `p99()`, and
`percentiles()` are convenience helpers. An empty histogram returns `None`.
Histogram accuracy is bounded by the configured bucket widths; interpolation is
an estimate, not an exact order statistic. Histograms with identical bounds can
be merged with `merge()`, and `reset()` clears all observations.

### Counter Reset Handling

`MonotonicCounterSeries` stores timestamped absolute counter values and computes
reset-aware increases and rates. For adjacent ordered samples `(prev, curr)`:

- If `curr >= prev`, the increase is `curr - prev`.
- If `curr < prev`, a counter reset is assumed and `prev` is treated as if it
  restarted at zero; the increase is `curr`.

`calculate_counter_increase(values)` exposes this calculation directly.
`MonotonicCounterSeries.increase(start, end)` includes samples in `(start, end]`
and uses the latest sample at or before `start` as a baseline, so an exact
sample at the start contributes to continuity. `rate(start, end)` divides the
reset-aware increase by the requested query duration in seconds. Windows with
fewer than two usable samples return zero. Samples may be recorded out of order
and are ordered by timestamp. `MonotonicCounterSeries` also supports retention
pruning and optional `auto_prune=True`.

## SLO Definitions, Budgets, and Burn Rate

`SloDefinition(name, target, window=30d, indicator_type=...)` defines:

- `name`: non-empty single-line identifier.
- `target`: strict fraction in `(0, 1)`, for example `0.999`. A 100% target is
  rejected because its error-budget denominator is zero.
- `window`: positive compliance window, defaulting to 30 days.
- `indicator_type`: `availability` or `latency`.

Availability and latency objectives use the same `good`/`bad` ratio model. For
latency, classify requests as `good` when they meet the latency threshold and
`bad` otherwise before recording them.

Given a total event count `T = good + bad`, `bad = B`, and target `S`, the
allowed error ratio is `A = 1 - S`, observed error ratio is `E = B / T`, and:

```text
error budget fraction remaining = 1 - E / A = 1 - burn_rate
allowed errors                  = T * A
absolute budget remaining       = T * A - B
burn rate                       = E / A
```

No-traffic windows have zero observed error ratio, burn rate `0`, and 100%
budget remaining. Budget fractions and absolute counts may become negative when
the budget is overdrawn. `error_budget_remaining()` and `burn_rate()` accept
either raw good/bad counts or a `BucketSeries` plus a window, `now`, and clock.
`ComplianceResult` reports target, observed success ratio, budget, burn rate,
and whether `observed >= target`; it is generated by `compliance()` (alias
`evaluate_compliance`).

`burn_rate` uses the Google SRE workbook convention: a burn rate of `1x`
consumes the entire error budget over exactly one SLO window, `14.4x` consumes
it in `window / 14.4`, and so on.

### Budget Exhaustion Forecast

`forecast_exhaustion()` projects exhaustion linearly at the current burn rate:

```text
time_to_exhaustion = remaining_fraction * slo.window / current_burn_rate
exhausted_at       = now + time_to_exhaustion
```

- If `remaining_fraction <= 0`, the forecast is already exhausted at `now` with
  `time_to_exhaustion == 0`.
- If `current_burn_rate == 0`, exhaustion is `None` (it never occurs).
- Passing a `BucketSeries` calculates budget remaining over the SLO window and
  current burn over `burn_window` (default `1h`).

This is a linear projection, not a guarantee: bursts, traffic changes, and
resets alter future burn.

## Multywindow Burn-Rate Alerts

An `AlertRule` combines a long window and a short confirmation window:

```text
triggered = long_burn_rate >= threshold AND short_burn_rate >= threshold
```

Both windows must meet the threshold. `AlertEvaluator.evaluate(now)` returns one
`Alert` per configured rule, in rule order. Each result includes severity,
current `FIRING` or `RESOLVED` state, long/short burn rates, evaluation time,
and firing/resolution timestamps.

Resolution uses hysteresis: once firing, a rule remains `FIRING` while the
trigger condition is false and increments `consecutive_below_threshold`. It
transitions to `RESOLVED` only after `resolve_evaluations` consecutive
evaluations below threshold. A recovery before that count resets the counter to
zero while keeping the alert firing. `firing_alerts()` evaluates and filters to
active alerts. `reset()` clears all runtime state, and `resolve_evaluations` can
be overridden on the evaluator for every rule.

The default rules follow the workbook-inspired patterns below:

| Rule | Severity | Burn threshold | Long window | Short window | Default resolve evals |
| --- | --- | ---: | --- | --- | ---: |
| `page-fast-burn` | `PAGE` | `14.4x` | `1h` | `5m` | `3` |
| `ticket-medium-burn` | `TICKET` | `6.0x` | `6h` | `30m` | `3` |
| `ticket-slow-burn` | `TICKET` | `1.0x` | `3d` | `6h` | `3` |

Rules are evaluated independently, so a very high incident can satisfy both
page and ticket rules simultaneously. Notification routing or Alertmanager-style
inhibition should suppress lower-severity notifications when desired.

## Reports, Rollups, and Anomalies

`build_slo_report(items, now=..., clock=..., burn_windows=(1h, 6h))` accepts
`(SloDefinition, BucketSeries)` pairs as a sequence or a mapping. Each
`SloReportEntry` contains the target, observed success ratio, counts, error
budget remaining as a fraction and percentage, burn rates keyed by compact
window labels (`1h`, `6h`), compliance flag, and status.

Status classification is deterministic:

| Status | Condition |
| --- | --- |
| `BREACHED` | `observed < target` or error budget is negative |
| `AT_RISK` | Budget remaining is at or below 50%, or any configured burn rate is at least `6x` |
| `HEALTHY` | Compliant, budget above 50%, and all burn rates below `6x` |

`SloReport.to_markdown()` / `render_markdown()` renders a markdown table with
target and observed percentages, budget remaining, burn rates, and status.
`SloReport.to_dict()` / `render_json_dict()` returns a JSON-compatible
dictionary with stable format metadata:

```json
{
  "format": "flowforge.slo.report",
  "version": 1,
  "generated_at": "2026-01-06T00:00:00+00:00",
  "slos": []
}
```

`SloReport.to_json()` serializes that dictionary. `daily_records()` splits a
bucket-series query into UTC calendar-day `DailyRecord` values.

### Weekly Summaries

`aggregate_weekly(records)` groups `DailyRecord` values into Monday-Sunday ISO
weeks. Each `WeeklySummary` includes the inclusive start/end dates, total good
and bad counts, observed ratio, error ratio, and the number of unique recorded
days. Summaries are returned in chronological order.

### Top Error Contributors

`top_error_contributors(records, limit=None)` groups error counts by label and
returns `ErrorContributor` values sorted by descending count then ascending
label. Each contributor exposes its count, share as a fraction, and
`share_percent`. Inputs may be `LabeledError`, `DailyRecord.error_labels`,
`(label, count)` tuples, or label-to-count mappings.

### Daily Error-Ratio Anomalies

`detect_anomalies(records, lookback=7, threshold=3.0, min_periods=2)` aggregates
multiple records for the same day, computes each day's error ratio, and compares
it with the previous up to `lookback` recorded days (excluding the current day).
The trailing mean and population standard deviation are calculated with
`statistics.fmean` and `statistics.pstdev`:

```text
z = (current_error_ratio - trailing_mean) / trailing_std
```

A day is flagged when `z >= threshold`, focusing on high error-ratio spikes.
Days with fewer than `min_periods` trailing samples receive `z_score=None` and
are not flagged. When trailing variance is zero, a higher current ratio produces
`+inf` (flagged) and a lower ratio produces `-inf` (not flagged). `anomaly_days()`
returns only the flagged dates.

## Usage

```python
from datetime import datetime, timedelta, timezone

from flowforge.slo import (
    AlertEvaluator,
    BucketSeries,
    SloDefinition,
    build_slo_report,
)


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


end = datetime(2026, 1, 6, tzinfo=timezone.utc)
clock = FixedClock(end)
metrics = BucketSeries("1m", clock=clock, retention=timedelta(days=31))

# Record the last hour: 980 good and 20 bad requests per minute.
for minute in range(60):
    stamp = end - timedelta(minutes=60 - minute, seconds=30)
    metrics.record(stamp, good=980, bad=20)

slo = SloDefinition("checkout-availability", target=0.999, window=timedelta(days=30))
evaluator = AlertEvaluator(slo, metrics, clock=clock)
alerts = evaluator.evaluate()  # PAGE page-fast-burn fires at 20x burn.

report = build_slo_report([(slo, metrics)], clock=clock)
print(report.to_markdown())
payload = report.to_dict()
```

For deterministic tests, inject any object exposing `now()` or a zero-argument
callable returning a datetime. Explicit `now=` arguments always take precedence
over a configured clock.

## Operational Notes

- All windows, queries, and retention cutoffs are evaluated in UTC.
- `BucketSeries` and `HistogramBuckets` are in-memory structures; persistence,
  multi-process aggregation, and locking are intentionally outside this package.
- Partial-bucket prorating and histogram interpolation are approximations based
  on stored bucket totals, and linear budget forecasts assume constant future
  burn.
- Invalid inputs raise `SloValidationError` subclasses such as
  `TimeWindowError`, `BucketSeriesError`, `HistogramError`, and
  `AlertConfigurationError` with structured details.

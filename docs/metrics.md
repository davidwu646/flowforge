# Prometheus Metrics and Health Checks

The `flowforge.metrics` package provides a thread-safe, standard-library-only
metric registry, Prometheus text exposition, and readiness/liveness health
checks.

## Metric Registry

```python
from flowforge.metrics import MetricRegistry

registry = MetricRegistry(clock=clock)
requests = registry.counter("requests_total", "HTTP requests", label_names=["route"])
requests.labels(route="home").inc()

temperature = registry.gauge("temperature_celsius", label_names=["zone"])
temperature.labels(zone="north").set(21.5)

latency = registry.histogram(
    "request_latency_seconds",
    label_names=["route"],
    buckets=[0.01, 0.1, 1.0],
)
latency.labels(route="home").observe(0.08)
```

Available metric types are `Counter`, `Gauge`, `Histogram`, `Summary`, `Info`,
and `Enum` (exposed as OpenMetrics `stateset`). Each metric supports a fixed
`label_names` schema, cached labeled children via `.labels(...)`, a
per-metric series limit, and a `clear()`/`reset()` operation.

Use `registry.snapshot()` for a JSON-serializable view and
`registry.render_prometheus()` for Prometheus text output.

## Exposition

```python
from flowforge.metrics import parse_exposition, render_exposition

text = render_exposition(registry)
samples = parse_exposition(text)  # list[Sample(name, labels, value)]
```

`render_exposition` emits `# HELP`/`# TYPE` metadata, escaped label values and
help text, histogram `_bucket`/`_sum`/`_count` samples, summary quantiles, and
optional timestamps. Pass `openmetrics=True` to emit `info`/`stateset` types
and the `# EOF` marker.

`parse_exposition` ignores comments, metadata, and blank lines. Malformed
samples raise `ExpositionParseError` with a 1-based `line_number`; timestamps
and trailing exemplars are accepted and ignored.

## Health Checks

```python
from flowforge.metrics import HealthRegistry

health = HealthRegistry(cache_ttl=5.0, clock=clock)
health.register("database", lambda: True, kind="readiness")
health.register("worker", lambda: {"status": "degraded", "message": "busy"}, kind="liveness")

report = health.check_all()
readiness = health.check_all("readiness")
as_dict = health.to_dict()
```

Checks return a boolean, a status string (`up`, `degraded`, `down` or common
aliases), or a mapping with `status`/`healthy`/`ok`, `message`, and `details`.
Exceptions and invalid results are reported as `down`.

`check_all()` aggregates with precedence `down` > `degraded` > `up` and returns
`status`, `checks`, `summary`, and `checked_at`. Results are cached per check
for `cache_ttl` seconds (0 disables caching); pass `refresh=True` to bypass the
cache. `check_readiness()` and `check_liveness()` are convenience wrappers.

# FlowForge v0.8 Benchmarks

`bench_v08.py` is a dependency-free baseline for the v0.8 packages. It covers
the main hot paths without asserting platform-specific thresholds:

- `layout`: deterministic DAG layout over 100 and 500 nodes.
- `search.query`: a multi-term query against an index of 1,000 documents.
- `compile`: editor document compilation over 500 nodes.
- `metrics.render`: Prometheus exposition rendering for a labeled registry.

## Run

```bash
PYTHONPATH=src python3 benchmarks/bench_v08.py
PYTHONPATH=src python3 benchmarks/bench_v08.py --quick
```

The default run uses the full workload sizes. `--quick` reduces node, document,
metric, and iteration counts so the smoke baseline finishes comfortably within
30 seconds on a typical developer machine.

## Output

Each row reports the workload name, scale, timed runs per sample, best and
average latency in milliseconds, and best-case operations per second. Results
are wall-clock measurements from `time.perf_counter()` and should be compared
on the same interpreter and machine; they are not CI pass/fail gates.

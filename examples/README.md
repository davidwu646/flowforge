# FlowForge Examples

Compact, dependency-free examples using FlowForge's public APIs:

- `editor_workflow.py` builds a three-node, two-edge editor document, lays it out, lints it, and compiles it.
- `runtime_pipeline.py` executes a fetch/transform/publish pipeline with the runtime executor.
- `search_and_metrics.py` indexes sample workflows, queries the inverted index, and renders Prometheus metrics.

Run any example from the repository root:

```bash
PYTHONPATH=src python3 examples/editor_workflow.py
PYTHONPATH=src python3 examples/runtime_pipeline.py
PYTHONPATH=src python3 examples/search_and_metrics.py
```

Run the example test suite:

```bash
PYTHONPATH=src python3 -m unittest tests.test_examples -v
```

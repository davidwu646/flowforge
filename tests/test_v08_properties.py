"""Seeded property and round-trip tests for the FlowForge v0.8 packages."""

from __future__ import annotations

import json
import math
import random
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from flowforge.config import AppSettings, parse_dotenv
from flowforge.editor import (
    EditorDocument,
    EditorEdge,
    EditorGroup,
    EditorNode,
    EditorPort,
    LayoutOptions,
    Point,
    Size,
    Viewport,
    apply_layout,
    apply_patch,
    diff,
    document_hash,
    document_to_dict,
    dumps,
    export_generic,
    export_n8n,
    import_generic,
    import_n8n,
    invert_patch,
    layout_document,
    loads,
    document_from_dict,
)
from flowforge.metrics import (
    MetricRegistry,
    parse_exposition,
    render_exposition,
)
from flowforge.search import DuplicateDocumentError, InvertedIndex


BASE_CREATED = datetime(2026, 1, 1, tzinfo=timezone.utc)
CASE_COUNT = 10
SEARCH_VOCABULARY = (
    "alpha",
    "bravo",
    "charlie",
    "delta",
    "echo",
    "foxtrot",
    "golf",
    "hotel",
    "india",
    "juliet",
    "kilo",
    "lima",
    "mike",
    "november",
    "oscar",
    "papa",
    "quebec",
    "romeo",
    "sierra",
    "tango",
    "uniform",
    "victor",
    "whiskey",
    "xray",
    "yankee",
    "zulu",
)


def _random_config(rng: random.Random) -> dict[str, Any]:
    config: dict[str, Any] = {
        "retries": rng.randint(0, 5),
        "mode": rng.choice(SEARCH_VOCABULARY),
        "nested": {
            "enabled": rng.choice((True, False)),
            "ratio": round(rng.uniform(0.0, 1.0), 4),
            "items": [rng.randint(0, 9), rng.choice(SEARCH_VOCABULARY)],
        },
    }
    if rng.random() < 0.5:
        config["optional"] = None
    return config


def _random_document(
    rng: random.Random,
    *,
    document_id: str = "property-doc",
    version: int = 1,
    node_count: int | None = None,
    created: datetime = BASE_CREATED,
    updated: datetime | None = None,
) -> EditorDocument:
    count = rng.randint(1, 12) if node_count is None else node_count
    nodes: list[EditorNode] = []
    for index in range(count):
        inputs = ["in"] + (["in2"] if rng.random() < 0.4 else [])
        outputs = ["out"] + (["out2"] if rng.random() < 0.4 else [])
        nodes.append(
            EditorNode(
                id=f"n{index}",
                type=rng.choice(("task", "action", "transform", "http")),
                label=f"Node {index} {rng.choice(SEARCH_VOCABULARY)}",
                position=Point(
                    round(rng.uniform(-500.0, 500.0), 2),
                    round(rng.uniform(-500.0, 500.0), 2),
                ),
                size=Size(rng.randint(40, 300), rng.randint(20, 200)),
                config=_random_config(rng),
                inputs=tuple(
                    EditorPort(
                        id=port_id,
                        label=port_id.title(),
                        type="any",
                        required=port_id == "in",
                    )
                    for port_id in inputs
                ),
                outputs=tuple(EditorPort(id=port_id) for port_id in outputs),
                disabled=rng.random() < 0.2,
                notes=f"note {rng.randint(0, 100)}" if rng.random() < 0.5 else "",
            )
        )

    edges: list[EditorEdge] = []
    edge_index = 0
    for source_index in range(count):
        for target_index in range(source_index + 1, count):
            if rng.random() < 0.25:
                source_port = rng.choice([port.id for port in nodes[source_index].outputs])
                target_port = rng.choice([port.id for port in nodes[target_index].inputs])
                edges.append(
                    EditorEdge(
                        id=f"e{edge_index}",
                        source=f"n{source_index}",
                        target=f"n{target_index}",
                        source_port=source_port,
                        target_port=target_port,
                        label=f"edge {edge_index}" if rng.random() < 0.4 else "",
                        condition=(
                            f"value > {rng.randint(0, 9)}" if rng.random() < 0.3 else None
                        ),
                    )
                )
                edge_index += 1

    groups: list[EditorGroup] = []
    node_ids = [node.id for node in nodes]
    for group_index in range(rng.randint(0, min(3, count))):
        members = tuple(
            sorted(rng.sample(node_ids, rng.randint(1, count)))
        )
        groups.append(
            EditorGroup(
                id=f"g{group_index}",
                label=f"Group {group_index}",
                node_ids=members,
                color=f"#{rng.randint(0, 0xFFFFFF):06x}",
                collapsed=rng.random() < 0.3,
            )
        )

    if updated is None:
        updated = created + timedelta(seconds=rng.randint(0, 10_000))
    return EditorDocument(
        id=document_id,
        name=f"Document {rng.choice(SEARCH_VOCABULARY)}",
        version=version,
        nodes=tuple(nodes),
        edges=tuple(edges),
        groups=tuple(groups),
        viewport=Viewport(
            pan=Point(
                round(rng.uniform(-200.0, 200.0), 2),
                round(rng.uniform(-200.0, 200.0), 2),
            ),
            zoom=round(rng.uniform(0.25, 4.0), 2),
            width=float(rng.randint(0, 1920)),
            height=float(rng.randint(0, 1080)),
        ),
        metadata={
            "owner": rng.choice(SEARCH_VOCABULARY),
            "tags": list(rng.sample(SEARCH_VOCABULARY, 2)),
            "nested": {"priority": rng.randint(1, 5)},
        },
        created=created,
        updated=updated,
    )


def _generic_schema_document(rng: random.Random, *, document_id: str) -> EditorDocument:
    """Build a document constrained to the documented generic interchange schema."""

    count = rng.randint(2, 10)
    raw_nodes: list[dict[str, Any]] = [
        {
            "id": f"n{index}",
            "type": rng.choice(("task", "action", "transform", "http")),
            "label": f"Node {index} {rng.choice(SEARCH_VOCABULARY)}",
            "position": {
                "x": round(rng.uniform(-400.0, 400.0), 2),
                "y": round(rng.uniform(-400.0, 400.0), 2),
            },
            "config": _random_config(rng),
            "inputs": [],
            "outputs": [],
        }
        for index in range(count)
    ]
    edges: list[dict[str, Any]] = []
    edge_index = 0
    for source_index in range(count):
        for target_index in range(source_index + 1, count):
            if rng.random() < 0.3:
                raw_nodes[source_index]["outputs"] = [{"id": "out"}]
                raw_nodes[target_index]["inputs"] = [{"id": "in"}]
                edges.append(
                    {
                        "id": f"e{edge_index}",
                        "source": f"n{source_index}",
                        "target": f"n{target_index}",
                        "source_port": "out",
                        "target_port": "in",
                    }
                )
                edge_index += 1
    groups = [
        {
            "id": "g0",
            "label": f"Group {rng.choice(SEARCH_VOCABULARY)}",
            "node_ids": sorted(
                rng.sample([node["id"] for node in raw_nodes], rng.randint(1, count))
            ),
            "color": f"#{rng.randint(0, 0xFFFFFF):06x}",
            "collapsed": rng.random() < 0.3,
        }
    ]
    return document_from_dict(
        {
            "id": document_id,
            "name": f"Generic {rng.choice(SEARCH_VOCABULARY)}",
            "version": rng.randint(1, 5),
            "nodes": raw_nodes,
            "edges": edges,
            "groups": groups,
            "viewport": {
                "pan": {"x": round(rng.uniform(-100, 100), 2), "y": round(rng.uniform(-100, 100), 2)},
                "zoom": round(rng.uniform(0.5, 2.0), 2),
                "width": float(rng.randint(100, 1920)),
                "height": float(rng.randint(100, 1080)),
            },
            "metadata": {"owner": rng.choice(SEARCH_VOCABULARY)},
            "created": BASE_CREATED.isoformat(),
            "updated": (BASE_CREATED + timedelta(minutes=5)).isoformat(),
        }
    )


def _quote_dotenv(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _render_dotenv(values: dict[str, str], *, export_prefixes: bool = False) -> str:
    lines = ["# generated for property testing", ""]
    for index, (key, value) in enumerate(values.items()):
        prefix = "export " if export_prefixes and index % 2 else ""
        lines.append(f"{prefix}{key}={_quote_dotenv(value)}")
    return "\n".join(lines) + "\n"


def _add_seed_cases(
    case: type[unittest.TestCase],
    label: str,
    check: Callable[[unittest.TestCase, random.Random, int], None],
    *,
    seed_base: int,
) -> None:
    for case_index in range(CASE_COUNT):
        seed = seed_base + case_index

        def test(self: unittest.TestCase, seed: int = seed) -> None:
            check(self, random.Random(seed), seed)

        test.__name__ = f"test_{label}_case_{case_index:02d}"
        test.__doc__ = f"Seeded property case {case_index} (seed={seed})."
        setattr(case, test.__name__, test)


class EditorSerializationPropertyTests(unittest.TestCase):
    def _check(self, rng: random.Random, _seed: int) -> None:
        document = _random_document(rng)
        encoded = dumps(document)
        restored = loads(encoded)
        self.assertEqual(restored, document)
        self.assertEqual(dumps(restored), encoded)
        self.assertEqual(document_from_dict(document_to_dict(document)), document)
        self.assertEqual(document_hash(restored), document_hash(document_to_dict(document)))
        self.assertEqual(json.loads(encoded), document_to_dict(document))


class EditorPatchPropertyTests(unittest.TestCase):
    def _check(self, rng: random.Random, _seed: int) -> None:
        before = _random_document(rng, document_id="patch-doc", version=rng.randint(1, 5))
        after = _random_document(
            rng,
            document_id=before.id,
            version=before.version + 1,
            created=before.created,
            updated=before.updated + timedelta(seconds=rng.randint(1, 3600)),
        )
        patch = diff(before, after)
        self.assertEqual(apply_patch(before, patch), after)
        self.assertEqual(apply_patch(before, type(patch).from_dict(patch.to_dict())), after)
        inverse = invert_patch(patch, after)
        self.assertEqual(apply_patch(after, inverse), before)
        inverse_without_doc = invert_patch(patch)
        self.assertEqual(apply_patch(after, inverse_without_doc), before)


class EditorLayoutPropertyTests(unittest.TestCase):
    def _check(self, rng: random.Random, _seed: int) -> None:
        document = _random_document(rng, node_count=rng.randint(2, 15))
        options = LayoutOptions(
            direction=rng.choice(("LR", "TB")),
            layer_gap=rng.choice((20, 40, 80)),
            node_gap=rng.choice((10, 30, 50)),
            margin=rng.choice((0, 10, 25)),
            align=rng.choice(("start", "center", "end")),
            barycenter_sweeps=rng.randint(0, 4),
        )
        first = layout_document(document, options)
        second = layout_document(document, options)
        restored = loads(dumps(document))
        third = layout_document(restored, options)
        self.assertEqual(first.positions, second.positions)
        self.assertEqual(first.positions, third.positions)
        self.assertEqual(first.bounds, second.bounds)
        self.assertEqual(first.bounds, third.bounds)
        self.assertEqual(first.layers, second.layers)
        self.assertEqual(first.layers, third.layers)
        self.assertEqual(first.crossings, second.crossings)
        self.assertEqual(first.crossings, third.crossings)
        laid_out = apply_layout(document, first)
        self.assertEqual([node.id for node in laid_out.nodes], [node.id for node in document.nodes])
        for node in laid_out.nodes:
            self.assertEqual(node.position, first.positions[node.id])


class EditorGenericInterchangePropertyTests(unittest.TestCase):
    def _check(self, rng: random.Random, seed: int) -> None:
        original = _generic_schema_document(rng, document_id=f"generic-{seed}")
        exported = export_generic(original)
        restored = import_generic(json.loads(json.dumps(exported))).document
        self.assertEqual(restored, original)


class EditorN8nInterchangePropertyTests(unittest.TestCase):
    def _check(self, rng: random.Random, seed: int) -> None:
        original = _random_document(rng, document_id=f"n8n-{seed}")
        exported = export_n8n(original)
        restored = import_n8n(json.loads(json.dumps(exported))).document
        self.assertEqual(restored.nodes, original.nodes)
        self.assertEqual(restored.edges, original.edges)
        self.assertEqual(restored.groups, original.groups)
        self.assertEqual(restored, original)


class SearchIndexPropertyTests(unittest.TestCase):
    def _check(self, rng: random.Random, _seed: int) -> None:
        index = InvertedIndex(stem=False)
        documents: dict[str, dict[str, Any]] = {}
        for number in range(rng.randint(8, 30)):
            document_id = f"doc-{number}"
            fields = {
                "title": " ".join(rng.sample(SEARCH_VOCABULARY, rng.randint(1, 3))),
                "body": " ".join(rng.sample(SEARCH_VOCABULARY, rng.randint(2, 5))),
                "tags": rng.sample(SEARCH_VOCABULARY, rng.randint(0, 3)),
            }
            index.add(document_id, fields)
            documents[document_id] = fields

        with self.assertRaises(DuplicateDocumentError):
            index.add("doc-0", {"title": "duplicate"})

        def expected_ids(term: str, active: dict[str, dict[str, Any]]) -> set[str]:
            return {
                document_id
                for document_id, fields in active.items()
                if term in fields["title"].split()
                or term in fields["body"].split()
                or term in fields["tags"]
            }

        for term in SEARCH_VOCABULARY:
            result = index.search(term, page_size=1000, highlight=False)
            self.assertEqual({hit.id for hit in result}, expected_ids(term, documents))
            self.assertEqual(result.total, len(expected_ids(term, documents)))

        remove_count = rng.randint(0, len(documents) // 2)
        removed = rng.sample(sorted(documents), remove_count)
        for document_id in removed:
            self.assertTrue(index.remove(document_id))
            self.assertFalse(index.remove(document_id))
            self.assertNotIn(document_id, index)
            self.assertIsNone(index.get(document_id))
            del documents[document_id]
        self.assertEqual(index.stats().document_count, len(documents))

        for term in SEARCH_VOCABULARY:
            result = index.search(term, page_size=1000, highlight=False)
            self.assertEqual({hit.id for hit in result}, expected_ids(term, documents))

        if removed:
            revived_id = removed[0]
            revived_fields = {
                "title": SEARCH_VOCABULARY[0],
                "body": " ".join(rng.sample(SEARCH_VOCABULARY[1:], 2)),
                "tags": [],
            }
            index.add(revived_id, revived_fields)
            documents[revived_id] = revived_fields
            for term in SEARCH_VOCABULARY:
                result = index.search(term, page_size=1000, highlight=False)
                self.assertEqual({hit.id for hit in result}, expected_ids(term, documents))

        index.clear()
        self.assertEqual(len(index), 0)
        self.assertEqual(index.stats().document_count, 0)
        self.assertEqual(index.search(SEARCH_VOCABULARY[0]).total, 0)


class MetricsPropertyTests(unittest.TestCase):
    def _check(self, rng: random.Random, seed: int) -> None:
        registry = MetricRegistry(clock=lambda: 1000.0 + seed)
        counter = registry.counter(
            "requests_total", "Total requests", label_names=["route"]
        )
        expected_counter: dict[str, float] = {}
        for route in ("home", "api", "edge"):
            increment = rng.randint(1, 20)
            expected_counter[route] = float(increment)
            counter.labels(route=route).inc(increment)

        gauge_value = round(rng.uniform(-100.0, 100.0), 4)
        registry.gauge("workers_current", "Current workers").set(gauge_value)

        histogram = registry.histogram(
            "latency_seconds", "Latency", buckets=[0.1, 0.5, 1.0]
        )
        observations = [round(rng.uniform(0.0, 2.0), 4) for _ in range(rng.randint(2, 8))]
        for value in observations:
            histogram.observe(value)

        summary = registry.summary(
            "payload_bytes", "Payload", quantiles=[0.5, 0.9]
        )
        summary_observations = [
            float(rng.randint(1, 5000)) for _ in range(rng.randint(2, 6))
        ]
        for value in summary_observations:
            summary.observe(value)

        escaped_label = rng.choice(('plain', 'quote " and slash \\', 'line\nbreak'))
        registry.gauge("escaped_gauge", "Escaped labels", label_names=["text"]).set(
            round(rng.uniform(0.1, 9.9), 3), {"text": escaped_label}
        )

        for openmetrics in (False, True):
            text = render_exposition(registry, openmetrics=openmetrics)
            samples = parse_exposition(text)
            self.assertTrue(samples)
            self.assertTrue(all(not math.isnan(sample.value) for sample in samples))
            by_key: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {
                (sample.name, tuple(sorted(sample.labels.items()))): sample.value
                for sample in samples
            }
            for route, expected in expected_counter.items():
                key = ("requests_total", (("route", route),))
                self.assertAlmostEqual(by_key[key], expected)
            self.assertAlmostEqual(
                by_key[("workers_current", ())], gauge_value, places=4
            )
            self.assertAlmostEqual(
                by_key[("latency_seconds_count", ())], float(len(observations))
            )
            self.assertAlmostEqual(
                by_key[("latency_seconds_sum", ())], sum(observations), places=4
            )
            self.assertAlmostEqual(
                by_key[("payload_bytes_count", ())],
                float(len(summary_observations)),
            )
            self.assertAlmostEqual(
                by_key[("escaped_gauge", (("text", escaped_label),))],
                by_key[("escaped_gauge", (("text", escaped_label),))],
            )
            escaped_samples = [
                sample
                for sample in samples
                if sample.name == "escaped_gauge"
            ]
            self.assertEqual(escaped_samples[0].labels, {"text": escaped_label})


class ConfigDotenvPropertyTests(unittest.TestCase):
    def _check(self, rng: random.Random, seed: int) -> None:
        alphabet = "abcXYZ012 -_.:/#\"'\\\n\t"
        values: dict[str, str] = {}
        for index in range(rng.randint(1, 12)):
            length = rng.randint(0, 24)
            values[f"PROP_KEY_{index}"] = "".join(
                rng.choice(alphabet) for _ in range(length)
            )
        rendered = _render_dotenv(values, export_prefixes=True)
        parsed = parse_dotenv(rendered)
        self.assertEqual(parsed, values)

        expected = AppSettings(
            host=f"host-{seed}.example",
            port=rng.randint(1, 65535),
            workers=rng.randint(1, 16),
            log_level=rng.choice(("DEBUG", "INFO", "WARNING", "ERROR")),
            database_url=f"sqlite:///data-{seed}.db",
            redis_url=f"redis://localhost:6379/{seed}",
            secret_key=f"secret-{seed}",
            feature_flags={
                "beta": rng.choice((True, False)),
                "limit": rng.randint(1, 100),
                "label": f"flag-{seed}",
            },
            request_timeout=round(rng.uniform(1.0, 120.0), 2),
            max_request_body=rng.randint(1024, 10_000_000),
            profile=rng.choice(("dev", "test", "staging")),
        )
        env = {
            "FLOWFORGE_HOST": expected.host,
            "FLOWFORGE_PORT": str(expected.port),
            "FLOWFORGE_WORKERS": str(expected.workers),
            "FLOWFORGE_LOG_LEVEL": expected.log_level,
            "FLOWFORGE_DATABASE_URL": expected.database_url,
            "FLOWFORGE_REDIS_URL": expected.redis_url,
            "FLOWFORGE_SECRET_KEY": expected.secret_key,
            "FLOWFORGE_FEATURE_FLAGS": json.dumps(expected.feature_flags),
            "FLOWFORGE_REQUEST_TIMEOUT": str(expected.request_timeout),
            "FLOWFORGE_MAX_REQUEST_BODY": str(expected.max_request_body),
            "FLOWFORGE_PROFILE": expected.profile,
        }
        settings = AppSettings.from_env(parse_dotenv(_render_dotenv(env)))
        self.assertEqual(settings, expected)


_add_seed_cases(
    EditorSerializationPropertyTests,
    "document_serialization_roundtrip",
    EditorSerializationPropertyTests._check,
    seed_base=808_100,
)
_add_seed_cases(
    EditorPatchPropertyTests,
    "document_diff_apply_roundtrip",
    EditorPatchPropertyTests._check,
    seed_base=808_200,
)
_add_seed_cases(
    EditorLayoutPropertyTests,
    "layout_determinism",
    EditorLayoutPropertyTests._check,
    seed_base=808_300,
)
_add_seed_cases(
    EditorGenericInterchangePropertyTests,
    "generic_interchange_roundtrip",
    EditorGenericInterchangePropertyTests._check,
    seed_base=808_400,
)
_add_seed_cases(
    EditorN8nInterchangePropertyTests,
    "n8n_interchange_roundtrip",
    EditorN8nInterchangePropertyTests._check,
    seed_base=808_500,
)
_add_seed_cases(
    SearchIndexPropertyTests,
    "search_index_add_remove_consistency",
    SearchIndexPropertyTests._check,
    seed_base=808_600,
)
_add_seed_cases(
    MetricsPropertyTests,
    "metrics_render_parse",
    MetricsPropertyTests._check,
    seed_base=808_700,
)
_add_seed_cases(
    ConfigDotenvPropertyTests,
    "config_dotenv_roundtrip",
    ConfigDotenvPropertyTests._check,
    seed_base=808_800,
)


if __name__ == "__main__":
    unittest.main()

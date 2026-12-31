"""Tests for the compact FlowForge examples."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
for path in (ROOT, SRC):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from examples.editor_workflow import main as editor_main
from examples.runtime_pipeline import main as runtime_main
from examples.search_and_metrics import main as search_metrics_main


class TestEditorWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.result = editor_main()

    def test_main_returns_dict(self) -> None:
        self.assertIsInstance(self.result, dict)

    def test_document_identity(self) -> None:
        document = self.result["document"]
        self.assertEqual(document["id"], "editor-example")
        self.assertEqual(document["name"], "Three Node Editor Workflow")

    def test_document_has_three_nodes_and_two_edges(self) -> None:
        document = self.result["document"]
        self.assertEqual(document["node_count"], 3)
        self.assertEqual(document["edge_count"], 2)

    def test_layout_contains_every_node(self) -> None:
        positions = self.result["layout"]["positions"]
        self.assertEqual(set(positions), {"fetch", "transform", "publish"})

    def test_layout_uses_requested_direction_and_layers(self) -> None:
        layout = self.result["layout"]
        self.assertEqual(layout["direction"], "LR")
        self.assertEqual(layout["layers"], [["fetch"], ["transform"], ["publish"]])

    def test_layout_has_no_crossings(self) -> None:
        self.assertEqual(self.result["layout"]["crossings"], 0)

    def test_layout_bounds_are_positive(self) -> None:
        bounds = self.result["layout"]["bounds"]
        self.assertGreater(bounds["width"], 0)
        self.assertGreater(bounds["height"], 0)

    def test_lint_has_no_errors(self) -> None:
        lint = self.result["lint"]
        self.assertFalse(lint["has_errors"])
        self.assertEqual(lint["error_count"], 0)

    def test_compile_succeeds(self) -> None:
        self.assertTrue(self.result["compile"]["ok"])

    def test_compile_preserves_topological_order(self) -> None:
        self.assertEqual(
            self.result["compile"]["order"],
            ["fetch", "transform", "publish"],
        )

    def test_compile_identifies_entry_exit_and_hash(self) -> None:
        compile_result = self.result["compile"]
        self.assertEqual(compile_result["entry_nodes"], ["fetch"])
        self.assertEqual(compile_result["exit_nodes"], ["publish"])
        self.assertTrue(compile_result["source_hash"])


class TestRuntimePipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.result = runtime_main()

    def test_main_returns_dict(self) -> None:
        self.assertIsInstance(self.result, dict)

    def test_workflow_identity(self) -> None:
        self.assertEqual(self.result["workflow_id"], "orders-pipeline")
        self.assertEqual(self.result["run_id"], "runtime-example-run")

    def test_execution_succeeds(self) -> None:
        self.assertEqual(self.result["status"], "succeeded")
        self.assertEqual(self.result["attempt"], 1)

    def test_completed_order(self) -> None:
        self.assertEqual(
            self.result["completed_order"],
            ["fetch", "transform", "publish"],
        )

    def test_all_three_nodes_completed(self) -> None:
        self.assertEqual(self.result["node_count"], 3)
        self.assertEqual(
            set(self.result["node_statuses"].values()),
            {"succeeded"},
        )

    def test_fetch_output(self) -> None:
        self.assertEqual(
            self.result["node_outputs"]["fetch"]["items"],
            [2, 4, 6],
        )

    def test_transform_output(self) -> None:
        transform = self.result["node_outputs"]["transform"]
        self.assertEqual(transform["items"], [4, 8, 12])
        self.assertEqual(transform["total"], 24)

    def test_publish_output_is_final(self) -> None:
        self.assertTrue(self.result["final_output"]["published"])
        self.assertEqual(self.result["final_output"]["total"], 24)
        self.assertEqual(self.result["final_output"]["items"], [4, 8, 12])


class TestSearchAndMetrics(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.result = search_metrics_main()

    def test_main_returns_dict(self) -> None:
        self.assertIsInstance(self.result, dict)

    def test_search_query_and_total(self) -> None:
        search = self.result["search"]
        self.assertEqual(search["query"], "deploy")
        self.assertEqual(search["total"], 1)

    def test_search_returns_expected_hit(self) -> None:
        hit = self.result["search"]["hits"][0]
        self.assertEqual(hit["id"], "wf-deploy")
        self.assertGreater(hit["score"], 0)

    def test_search_hit_contains_highlights(self) -> None:
        hit = self.result["search"]["hits"][0]
        fragments = hit["highlights"]["body"]
        self.assertTrue(any("<mark>Deploy</mark>" in item for item in fragments))

    def test_search_hit_preserves_fields(self) -> None:
        hit = self.result["search"]["hits"][0]
        self.assertEqual(hit["fields"]["title"], "Production Deployment")
        self.assertEqual(hit["fields"]["tags"], ["ops", "deploy"])

    def test_search_suggestions(self) -> None:
        self.assertIn("deploy", self.result["search"]["suggestions"])

    def test_index_stats(self) -> None:
        stats = self.result["search"]["stats"]
        self.assertEqual(stats["document_count"], 3)
        self.assertGreater(stats["term_count"], 0)
        self.assertGreater(stats["token_count"], 0)

    def test_counter_values(self) -> None:
        metrics = self.result["metrics"]
        self.assertEqual(metrics["runs_succeeded"], 2)
        self.assertEqual(metrics["runs_failed"], 1)

    def test_gauge_value(self) -> None:
        self.assertEqual(self.result["metrics"]["queue_depth"], 3)

    def test_histogram_values(self) -> None:
        metrics = self.result["metrics"]
        self.assertEqual(metrics["latency_count"], 2)
        self.assertAlmostEqual(metrics["latency_sum"], 0.75)

    def test_exposition_contains_counter(self) -> None:
        exposition = self.result["metrics"]["exposition"]
        self.assertIn("# TYPE flowforge_runs_total counter", exposition)
        self.assertIn('flowforge_runs_total{status="succeeded"} 2.0', exposition)

    def test_exposition_contains_gauge_and_histogram(self) -> None:
        exposition = self.result["metrics"]["exposition"]
        self.assertIn("# TYPE flowforge_queue_depth gauge", exposition)
        self.assertIn("# TYPE flowforge_node_duration_seconds histogram", exposition)
        self.assertIn("flowforge_node_duration_seconds_count 2.0", exposition)


class TestExamplesDocumentationAndCli(unittest.TestCase):
    def test_readme_exists_and_describes_all_examples(self) -> None:
        readme = (ROOT / "examples" / "README.md").read_text(encoding="utf-8")
        self.assertIn("editor_workflow.py", readme)
        self.assertIn("runtime_pipeline.py", readme)
        self.assertIn("search_and_metrics.py", readme)

    def test_readme_contains_run_commands(self) -> None:
        readme = (ROOT / "examples" / "README.md").read_text(encoding="utf-8")
        self.assertIn("PYTHONPATH=src python3 examples/", readme)
        self.assertIn("unittest tests.test_examples", readme)

    def test_editor_script_runs_as_subprocess(self) -> None:
        env = os.environ.copy()
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = str(SRC) if not existing else f"{SRC}{os.pathsep}{existing}"
        completed = subprocess.run(
            [sys.executable, str(ROOT / "examples" / "editor_workflow.py")],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["compile"]["ok"])
        self.assertEqual(payload["document"]["node_count"], 3)


if __name__ == "__main__":
    unittest.main()

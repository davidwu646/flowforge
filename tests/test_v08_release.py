"""Release-consistency checks for FlowForge v0.8."""

from __future__ import annotations

import pathlib
import re
import unittest

from flowforge import __version__

ROOT = pathlib.Path(__file__).resolve().parents[1]


class V08ReleaseTests(unittest.TestCase):
    def test_version_at_least_080(self) -> None:
        parsed = tuple(int(part) for part in __version__.split("."))
        self.assertGreaterEqual(parsed, (0, 8, 0))

    def test_pyproject_version_matches(self) -> None:
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        match = re.search(r'^version = "([^"]+)"', text, re.MULTILINE)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), __version__)

    def test_readme_documents_v08(self) -> None:
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("v0.8", text)
        for name in ("editor", "editor_api", "adapters", "runtime", "streaming", "search", "metrics", "notifications"):
            self.assertIn(name, text)

    def test_plan_marks_v08_complete(self) -> None:
        text = (ROOT / "PLAN.md").read_text(encoding="utf-8")
        self.assertIn("v0.8", text)
        self.assertIn("0.8.0", text)

    def test_v08_docs_exist(self) -> None:
        for name in (
            "editor.md", "editor-api.md", "adapters.md", "runtime.md",
            "streaming.md", "search.md", "metrics.md", "deployment.md",
            "notifications.md", "cli.md",
        ):
            self.assertTrue((ROOT / "docs" / name).is_file(), name)

    def test_v08_packages_importable(self) -> None:
        import importlib

        for name in (
            "flowforge.editor", "flowforge.editor_api", "flowforge.adapters",
            "flowforge.runtime", "flowforge.streaming", "flowforge.search",
            "flowforge.metrics", "flowforge.config", "flowforge.notifications",
            "flowforge.cli_editor",
        ):
            self.assertIsNotNone(importlib.import_module(name), name)


if __name__ == "__main__":
    unittest.main()

"""Release-consistency checks for FlowForge v0.9."""

from __future__ import annotations

import importlib
import pathlib
import re
import unittest

from flowforge import __version__

ROOT = pathlib.Path(__file__).resolve().parents[1]

PACKAGES = (
    "rbac", "identity", "webhooks", "storage", "privacy",
    "feature_flags", "openapi", "environments", "forms",
)
DOCS = (
    "rbac.md", "identity.md", "webhooks.md", "storage.md", "privacy.md",
    "feature-flags.md", "openapi.md", "environments.md", "forms.md",
)


class V09ReleaseTests(unittest.TestCase):
    def test_version_is_090(self) -> None:
        self.assertEqual(__version__, "0.10.0")

    def test_pyproject_version_matches(self) -> None:
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        match = re.search(r'^version = "([^"]+)"', text, re.MULTILINE)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), __version__)

    def test_readme_documents_v09(self) -> None:
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("0.10.0", text)
        for name in PACKAGES:
            self.assertIn(name, text)

    def test_plan_marks_v09_complete(self) -> None:
        text = (ROOT / "PLAN.md").read_text(encoding="utf-8")
        self.assertIn("v0.9", text)
        self.assertIn("0.10.0", text)
        self.assertIn("已完成", text)

    def test_v09_docs_exist(self) -> None:
        for name in DOCS:
            self.assertTrue((ROOT / "docs" / name).is_file(), name)

    def test_v09_packages_importable_with_exports(self) -> None:
        for name in PACKAGES:
            module = importlib.import_module(f"flowforge.{name}")
            self.assertTrue(getattr(module, "__all__", None), name)


if __name__ == "__main__":
    unittest.main()

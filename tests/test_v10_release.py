"""Release-consistency checks for FlowForge v0.10."""

from __future__ import annotations

import importlib
import pathlib
import re
import unittest

from flowforge import __version__

ROOT = pathlib.Path(__file__).resolve().parents[1]

PACKAGE_EXPORTS = {
    "tracing": ("Tracer",),
    "alerts": ("AlertManager",),
    "billing": ("Invoice",),
}
DOCS = ("tracing.md", "alerts.md", "billing.md")


class V10ReleaseTests(unittest.TestCase):
    def test_version_is_010(self) -> None:
        self.assertEqual(__version__, "0.10.0")

    def test_pyproject_version_matches(self) -> None:
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        match = re.search(r'^version = "([^"]+)"', text, re.MULTILINE)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), __version__)

    def test_readme_documents_v010(self) -> None:
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("0.10.0", text)
        self.assertIn("可观测与商业化（v0.10）", text)

    def test_plan_documents_v010(self) -> None:
        text = (ROOT / "PLAN.md").read_text(encoding="utf-8")
        self.assertIn("v0.10", text)
        self.assertIn("0.10.0", text)
        self.assertIn("已完成", text)

    def test_v010_docs_exist(self) -> None:
        for name in DOCS:
            self.assertTrue((ROOT / "docs" / name).is_file(), name)

    def test_v010_packages_importable_with_exports(self) -> None:
        for package, symbols in PACKAGE_EXPORTS.items():
            module = importlib.import_module(f"flowforge.{package}")
            exported = getattr(module, "__all__", ())
            self.assertTrue(exported, package)
            for symbol in symbols:
                self.assertTrue(hasattr(module, symbol), f"{package}.{symbol}")
                self.assertIn(symbol, exported, f"{package}.{symbol}")


if __name__ == "__main__":
    unittest.main()

"""Tests for the FlowForge plugin scaffold generator."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flowforge.plugins import (
    PluginManifest,
    PluginManifestError,
    PluginNodeSpec,
    PluginScaffoldError,
    PluginScaffoldResult,
    create_plugin_scaffold,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"


def _generated_files(plugin_name: str) -> set[str]:
    """Return expected relative file paths for a plugin name."""

    package_name = plugin_name.replace("-", "_")
    return {
        "flowforge-plugin.json",
        "README.md",
        f"{package_name}/__init__.py",
        f"tests/test_{package_name}_plugin.py",
    }


class PluginScaffoldTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp_dir.cleanup)
        self.temp_root = Path(self._temp_dir.name)

    def test_generates_expected_project_and_structured_result(self) -> None:
        target = self.temp_root / "nested" / "demo-plugin"

        result = create_plugin_scaffold(
            target,
            "demo-plugin",
            version="1.2.3",
            description="Echo inputs for demos",
            author="FlowForge Team",
            capabilities=["scheduler", "network"],
        )

        self.assertIsInstance(result, PluginScaffoldResult)
        self.assertEqual(result.target_dir, target.resolve())
        self.assertEqual(set(result.files), _generated_files("demo-plugin"))
        self.assertEqual(result.generated_files, result.files)
        for relative_path in result.files:
            generated_path = result.target_dir / relative_path
            self.assertTrue(generated_path.is_file(), relative_path)

        payload = json.loads(
            (result.target_dir / "flowforge-plugin.json").read_text(encoding="utf-8")
        )
        self.assertEqual(PluginManifest.from_dict(payload), result.manifest)
        self.assertEqual(result.manifest.name, "demo-plugin")
        self.assertEqual(result.manifest.version, "1.2.3")
        self.assertEqual(
            result.manifest.capabilities,
            frozenset({"network", "scheduler"}),
        )
        self.assertEqual(result.manifest.entry_point, "demo_plugin:get_plugin_manifest")

    def test_manifest_json_supports_minimal_call(self) -> None:
        target = self.temp_root / "minimal"

        result = create_plugin_scaffold(target, "minimal")

        self.assertEqual(result.manifest.version, "0.1.0")
        self.assertEqual(result.manifest.description, "A FlowForge plugin.")
        self.assertEqual(result.manifest.author, "FlowForge")
        self.assertEqual(result.manifest.capabilities, frozenset())
        self.assertEqual(result.manifest.api_version, "1.0")
        self.assertEqual(result.manifest.min_flowforge_version, "0.6.0")
        self.assertEqual(set(result.files), _generated_files("minimal"))

    def test_digit_and_keyword_plugin_names_produce_importable_packages(self) -> None:
        for plugin_name, package_name in (
            ("2fa-plugin", "plugin_2fa_plugin"),
            ("class", "plugin_class"),
        ):
            with self.subTest(plugin_name=plugin_name):
                target = self.temp_root / plugin_name
                result = create_plugin_scaffold(target, plugin_name)

                self.assertEqual(
                    result.manifest.entry_point,
                    f"{package_name}:get_plugin_manifest",
                )
                self.assertTrue((target / package_name / "__init__.py").is_file())
                self.assertTrue(
                    (target / "tests" / f"test_{package_name}_plugin.py").is_file()
                )
                self.assertTrue(package_name.isidentifier())
                sys.path.insert(0, str(target))
                importlib.invalidate_caches()
                try:
                    module = importlib.import_module(package_name)
                    self.assertEqual(module.get_plugin_manifest(), result.manifest)
                    spec = module.get_node_specs()[0]
                    self.assertEqual(spec.node_type, f"{plugin_name}.echo")
                    self.assertEqual(
                        spec.handler({"ok": True}),
                        {"ok": True, "plugin": plugin_name},
                    )
                finally:
                    sys.modules.pop(package_name, None)
                    sys.path.remove(str(target))
                    importlib.invalidate_caches()

    def test_invalid_names_are_rejected_before_creating_target(self) -> None:
        invalid_names = ["DemoPlugin", "demo_plugin", "-demo", "demo-", "demo--plugin", ""]

        for plugin_name in invalid_names:
            with self.subTest(plugin_name=plugin_name):
                target = self.temp_root / f"invalid-{len(plugin_name)}-{plugin_name or 'empty'}"
                with self.assertRaises(PluginManifestError) as context:
                    create_plugin_scaffold(target, plugin_name)

                self.assertEqual(context.exception.field, "name")
                self.assertFalse(target.exists())

    def test_invalid_metadata_is_rejected_without_partial_writes(self) -> None:
        target = self.temp_root / "invalid-metadata"
        target.mkdir()

        with self.assertRaises(PluginManifestError):
            create_plugin_scaffold(target, "valid-name", version="v1.2.3")

        self.assertEqual(list(target.iterdir()), [])

    def test_existing_empty_directory_is_accepted(self) -> None:
        target = self.temp_root / "existing-empty"
        target.mkdir()

        result = create_plugin_scaffold(target, "existing-empty")

        self.assertEqual(result.target_dir, target.resolve())
        self.assertTrue((target / "flowforge-plugin.json").is_file())

    def test_non_empty_target_is_rejected_without_overwrite(self) -> None:
        target = self.temp_root / "existing-non-empty"
        target.mkdir()
        unrelated = target / "notes.txt"
        unrelated.write_text("keep me", encoding="utf-8")

        with self.assertRaises(PluginScaffoldError) as context:
            create_plugin_scaffold(target, "existing-non-empty")

        self.assertEqual(context.exception.details["reason"], "target_not_empty")
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "keep me")
        self.assertFalse((target / "flowforge-plugin.json").exists())

    def test_overwrite_replaces_known_files_and_preserves_unrelated_files(self) -> None:
        target = self.temp_root / "overwrite-plugin"
        create_plugin_scaffold(target, "overwrite-plugin", version="0.1.0")
        manifest_path = target / "flowforge-plugin.json"
        manifest_path.write_text('{"broken": true}\n', encoding="utf-8")
        unrelated = target / "local-notes.txt"
        unrelated.write_text("preserve", encoding="utf-8")

        result = create_plugin_scaffold(
            target,
            "overwrite-plugin",
            version="0.2.0",
            overwrite=True,
        )

        self.assertEqual(result.manifest.version, "0.2.0")
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], "0.2.0")
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "preserve")

    def test_overwrite_rejects_directory_at_known_file_path(self) -> None:
        target = self.temp_root / "conflicting-plugin"
        target.mkdir()
        conflict = target / "README.md"
        conflict.mkdir()

        with self.assertRaises(PluginScaffoldError) as context:
            create_plugin_scaffold(
                target,
                "conflicting-plugin",
                overwrite=True,
            )

        self.assertEqual(context.exception.details["reason"], "path_conflict")
        self.assertFalse((target / "flowforge-plugin.json").exists())
        self.assertTrue(conflict.is_dir())

    def test_overwrite_rejects_file_at_generated_parent_path(self) -> None:
        target = self.temp_root / "parent-conflict"
        target.mkdir()
        (target / "parent_conflict").write_text("file", encoding="utf-8")

        with self.assertRaises(PluginScaffoldError) as context:
            create_plugin_scaffold(target, "parent-conflict", overwrite=True)

        self.assertEqual(context.exception.details["reason"], "path_conflict")
        self.assertFalse((target / "flowforge-plugin.json").exists())

    def test_symbolic_link_target_directory_is_rejected(self) -> None:
        real_target = self.temp_root / "real-target"
        real_target.mkdir()
        link_target = self.temp_root / "linked-target"
        link_target.symlink_to(real_target, target_is_directory=True)

        with self.assertRaises(PluginScaffoldError) as context:
            create_plugin_scaffold(link_target, "linked-plugin")

        self.assertEqual(context.exception.details["reason"], "symlink_target")
        self.assertEqual(list(real_target.iterdir()), [])

    def test_symbolic_link_inside_target_is_rejected(self) -> None:
        target = self.temp_root / "symlink-inside"
        target.mkdir()
        external = self.temp_root / "external"
        external.mkdir()
        (target / "linked_plugin").symlink_to(external, target_is_directory=True)

        with self.assertRaises(PluginScaffoldError) as context:
            create_plugin_scaffold(target, "linked-plugin", overwrite=True)

        self.assertEqual(context.exception.details["reason"], "symlink_component")
        self.assertEqual(list(external.iterdir()), [])

    def test_symbolic_link_at_generated_file_is_rejected(self) -> None:
        target = self.temp_root / "symlink-file"
        target.mkdir()
        external_file = self.temp_root / "external.json"
        external_file.write_text("do not overwrite", encoding="utf-8")
        (target / "flowforge-plugin.json").symlink_to(external_file)

        with self.assertRaises(PluginScaffoldError) as context:
            create_plugin_scaffold(target, "symlink-file", overwrite=True)

        self.assertEqual(context.exception.details["reason"], "symlink_destination")
        self.assertEqual(external_file.read_text(encoding="utf-8"), "do not overwrite")

    def test_target_must_be_non_empty_path_like_value(self) -> None:
        with self.assertRaises(PluginScaffoldError) as context:
            create_plugin_scaffold("", "empty-target")

        self.assertEqual(context.exception.details["reason"], "invalid_target")

        with self.assertRaises(PluginScaffoldError) as type_context:
            create_plugin_scaffold(object(), "bad-target")  # type: ignore[arg-type]

        self.assertEqual(type_context.exception.details["reason"], "invalid_target")

    def test_generated_package_is_importable_and_echo_handler_behaves(self) -> None:
        plugin_name = "import-check"
        package_name = plugin_name.replace("-", "_")
        target = self.temp_root / plugin_name
        create_plugin_scaffold(target, plugin_name)

        sys.path.insert(0, str(target))
        importlib.invalidate_caches()
        try:
            module = importlib.import_module(package_name)
            manifest = module.get_plugin_manifest()
            specs = module.get_node_specs()

            self.assertEqual(manifest.name, plugin_name)
            self.assertEqual(len(specs), 1)
            spec = specs[0]
            self.assertIsInstance(spec, PluginNodeSpec)
            self.assertEqual(spec.node_type, f"{plugin_name}.echo")

            original = {"message": "hello", "value": 7}
            echoed = spec.handler(original)
            self.assertEqual(
                echoed,
                {"message": "hello", "value": 7, "plugin": plugin_name},
            )
            self.assertEqual(original, {"message": "hello", "value": 7})
        finally:
            sys.modules.pop(package_name, None)
            sys.path.remove(str(target))
            importlib.invalidate_caches()

    def test_generated_test_suite_passes_in_isolated_process(self) -> None:
        plugin_name = "run-generated-tests"
        target = self.temp_root / plugin_name
        create_plugin_scaffold(target, plugin_name)
        test_path = target / "tests" / "test_run_generated_tests_plugin.py"

        env = os.environ.copy()
        existing_pythonpath = env.get("PYTHONPATH")
        pythonpath_parts = [str(SRC_ROOT), str(target)]
        if existing_pythonpath:
            pythonpath_parts.append(existing_pythonpath)
        env["PYTHONPATH"] = os.pathsep.join(pythonpath_parts)

        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-s",
                str(test_path.parent),
                "-p",
                test_path.name,
                "-v",
            ],
            cwd=target,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("Ran 4 tests", completed.stderr)
        self.assertIn("OK", completed.stderr)

    def test_unicode_metadata_round_trips_through_json_and_package(self) -> None:
        plugin_name = "unicode-echo"
        target = self.temp_root / plugin_name
        description = "回显输入并附带插件名"

        result = create_plugin_scaffold(
            target,
            plugin_name,
            description=description,
            author="FlowForge 团队",
            capabilities=["filesystem"],
        )

        payload = json.loads(
            (target / "flowforge-plugin.json").read_text(encoding="utf-8")
        )
        self.assertEqual(payload["description"], description)
        self.assertEqual(payload["author"], "FlowForge 团队")
        self.assertEqual(PluginManifest.from_dict(payload), result.manifest)

    def test_readme_contains_installation_configuration_and_development_sections(self) -> None:
        target = self.temp_root / "readme-plugin"

        create_plugin_scaffold(target, "readme-plugin")

        readme = (target / "README.md").read_text(encoding="utf-8")
        self.assertIn("# readme-plugin", readme)
        self.assertIn("## Installation", readme)
        self.assertIn("## Configuration", readme)
        self.assertIn("## Development", readme)
        self.assertIn("readme-plugin.echo", readme)

    def test_write_failure_rolls_back_and_removes_temporary_files(self) -> None:
        target = self.temp_root / "rollback-plugin"
        create_plugin_scaffold(target, "rollback-plugin", version="0.1.0")
        manifest_path = target / "flowforge-plugin.json"
        previous_manifest = manifest_path.read_text(encoding="utf-8")
        original_replace = os.replace
        replace_calls = 0

        def flaky_replace(source: object, destination: object) -> None:
            nonlocal replace_calls
            replace_calls += 1
            if replace_calls == 2:
                raise OSError("simulated replace failure")
            original_replace(source, destination)

        with patch("flowforge.plugins.scaffold.os.replace", side_effect=flaky_replace):
            with self.assertRaises(PluginScaffoldError) as context:
                create_plugin_scaffold(
                    target,
                    "rollback-plugin",
                    version="0.9.0",
                    overwrite=True,
                )

        self.assertEqual(context.exception.details["reason"], "write_failed")
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), previous_manifest)
        self.assertEqual(list(target.rglob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()

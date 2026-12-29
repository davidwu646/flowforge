"""Tests for safe local filesystem plugin manifest discovery."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

from flowforge.plugins import (
    DEFAULT_MANIFEST_FILENAME,
    DiscoveredPluginManifest,
    PluginDiscoveryFailure,
    PluginError,
    PluginManifestDiscoveryError,
    PluginManifestDiscoveryResult,
    PluginManifestError,
    discover_plugin_manifests,
)


def make_payload(name: str = "demo-plugin", **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": name,
        "version": "1.2.3",
        "api_version": "1.0",
        "description": "Example plugin",
        "author": "FlowForge",
        "entry_point": "demo_plugin:manifest",
        "capabilities": ["network"],
        "min_flowforge_version": "0.6.0",
    }
    payload.update(overrides)
    return payload


def write_manifest(
    directory: Path,
    payload: dict[str, Any] | None = None,
    *,
    filename: str = DEFAULT_MANIFEST_FILENAME,
    raw_text: str | None = None,
    raw_bytes: bytes | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    manifest_path = directory / filename
    if raw_bytes is not None:
        manifest_path.write_bytes(raw_bytes)
    elif raw_text is not None:
        manifest_path.write_text(raw_text, encoding="utf-8")
    else:
        manifest_path.write_text(
            json.dumps(payload if payload is not None else make_payload()),
            encoding="utf-8",
        )
    return manifest_path


def create_symlink(
    test_case: unittest.TestCase,
    target: Path,
    link: Path,
    *,
    target_is_directory: bool,
) -> None:
    try:
        os.symlink(target, link, target_is_directory=target_is_directory)
    except (NotImplementedError, OSError) as exc:
        test_case.skipTest(f"Symbolic links are not supported: {exc}")


class PluginManifestLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.root = Path(temporary_directory.name)

    def test_discovers_multiple_plugins_with_source_paths(self) -> None:
        write_manifest(self.root / "second", make_payload("second-plugin"))
        first_path = write_manifest(self.root / "first", make_payload("first-plugin"))

        result = discover_plugin_manifests(self.root)

        self.assertIsInstance(result, PluginManifestDiscoveryResult)
        self.assertIsInstance(result.discovered, tuple)
        self.assertEqual(
            [item.manifest.name for item in result.discovered],
            ["first-plugin", "second-plugin"],
        )
        self.assertEqual(result.errors, ())
        self.assertTrue(result.ok)
        self.assertEqual(result.plugins, result.discovered)
        first = result.discovered[0]
        self.assertIsInstance(first, DiscoveredPluginManifest)
        self.assertEqual(first.source_path, first_path)
        self.assertEqual(first.path, first_path)
        self.assertEqual(first.manifest_path, first_path)
        self.assertEqual(first.directory, self.root / "first")

    def test_empty_root_returns_immutable_empty_result(self) -> None:
        result = discover_plugin_manifests(self.root)

        self.assertEqual(result.discovered, ())
        self.assertEqual(result.errors, ())
        self.assertTrue(result.ok)
        with self.assertRaises(FrozenInstanceError):
            result.errors = ()  # type: ignore[misc]

    def test_non_directory_root_is_reported_without_raising(self) -> None:
        root_file = self.root / "not-a-directory"
        root_file.write_text("content", encoding="utf-8")

        result = discover_plugin_manifests(root_file)

        self.assertEqual(result.discovered, ())
        self.assertEqual(len(result.errors), 1)
        error = result.errors[0]
        self.assertIsInstance(error, PluginManifestDiscoveryError)
        self.assertEqual(error.code, "root_not_directory")
        self.assertEqual(error.error_type, "NotADirectoryError")
        self.assertEqual(error.path, root_file)
        self.assertIsNone(error.directory)
        self.assertFalse(result.ok)

    def test_missing_root_is_reported_without_raising(self) -> None:
        missing = self.root / "missing"

        result = discover_plugin_manifests(missing)

        self.assertEqual(result.discovered, ())
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.errors[0].code, "root_not_found")
        self.assertEqual(result.errors[0].path, missing)

    def test_bad_json_is_collected_while_good_plugins_continue(self) -> None:
        bad_path = write_manifest(self.root / "a-bad", raw_text="{not valid json")
        write_manifest(self.root / "z-good", make_payload("good-plugin"))

        result = discover_plugin_manifests(self.root)

        self.assertEqual(
            [item.manifest.name for item in result.discovered],
            ["good-plugin"],
        )
        self.assertEqual(len(result.errors), 1)
        error = result.errors[0]
        self.assertEqual(error.code, "invalid_json")
        self.assertEqual(error.error_type, "JSONDecodeError")
        self.assertEqual(error.path, bad_path)
        self.assertEqual(error.directory, self.root / "a-bad")

    def test_invalid_utf8_is_collected_as_structured_error(self) -> None:
        manifest_path = write_manifest(self.root / "plugin", raw_bytes=b"\xff\xfe\xfa")

        result = discover_plugin_manifests(self.root)

        self.assertEqual(result.discovered, ())
        self.assertEqual(len(result.errors), 1)
        error = result.errors[0]
        self.assertEqual(error.code, "invalid_utf8")
        self.assertEqual(error.error_type, "UnicodeDecodeError")
        self.assertEqual(error.path, manifest_path)

    def test_manifest_validation_failure_retains_field_details(self) -> None:
        invalid_path = write_manifest(
            self.root / "a-invalid",
            make_payload(name="Invalid Name"),
        )
        write_manifest(self.root / "b-valid", make_payload("valid-plugin"))

        result = discover_plugin_manifests(self.root)

        self.assertEqual(
            [item.manifest.name for item in result.discovered],
            ["valid-plugin"],
        )
        self.assertEqual(len(result.errors), 1)
        error = result.errors[0]
        self.assertEqual(error.code, "invalid_manifest")
        self.assertEqual(error.error_type, PluginManifestError.__name__)
        self.assertEqual(error.field, "name")
        self.assertEqual(error.reason, "invalid_name")
        self.assertEqual(error.path, invalid_path)

    def test_non_object_json_is_rejected_by_manifest_validation(self) -> None:
        manifest_path = write_manifest(self.root / "plugin", raw_text="[]")

        result = discover_plugin_manifests(self.root)

        self.assertEqual(result.discovered, ())
        self.assertEqual(len(result.errors), 1)
        error = result.errors[0]
        self.assertEqual(error.code, "invalid_manifest")
        self.assertEqual(error.field, "manifest")
        self.assertEqual(error.reason, "invalid_type")
        self.assertEqual(error.path, manifest_path)

    def test_duplicate_names_keep_first_plugin_by_directory_order(self) -> None:
        write_manifest(
            self.root / "c-third",
            make_payload("duplicate-plugin", version="3.0.0"),
        )
        first_path = write_manifest(
            self.root / "a-first",
            make_payload("duplicate-plugin", version="1.0.0"),
        )
        second_path = write_manifest(
            self.root / "b-second",
            make_payload("duplicate-plugin", version="2.0.0"),
        )

        result = discover_plugin_manifests(self.root)

        self.assertEqual(len(result.discovered), 1)
        self.assertEqual(result.discovered[0].manifest.version, "1.0.0")
        self.assertEqual(result.discovered[0].source_path, first_path)
        self.assertEqual(len(result.errors), 2)
        self.assertEqual(
            [error.code for error in result.errors],
            ["duplicate_plugin_name", "duplicate_plugin_name"],
        )
        self.assertEqual(
            [error.path for error in result.errors],
            [second_path, self.root / "c-third" / DEFAULT_MANIFEST_FILENAME],
        )
        self.assertTrue(
            all(error.plugin_name == "duplicate-plugin" for error in result.errors)
        )

    def test_symlink_manifest_is_rejected(self) -> None:
        target = write_manifest(
            self.root / "manifest-target",
            make_payload("linked-manifest"),
            filename="target.json",
        )
        plugin_directory = self.root / "plugin"
        plugin_directory.mkdir()
        linked_manifest = plugin_directory / DEFAULT_MANIFEST_FILENAME
        create_symlink(
            self,
            target,
            linked_manifest,
            target_is_directory=False,
        )

        result = discover_plugin_manifests(self.root)

        self.assertEqual(result.discovered, ())
        self.assertEqual(len(result.errors), 1)
        error = result.errors[0]
        self.assertEqual(error.code, "symlink_manifest")
        self.assertEqual(error.path, linked_manifest)
        self.assertEqual(error.directory, plugin_directory)

    def test_symlink_directory_is_rejected(self) -> None:
        external_directory = tempfile.TemporaryDirectory()
        self.addCleanup(external_directory.cleanup)
        target_directory = Path(external_directory.name) / "external-plugin"
        write_manifest(target_directory, make_payload("linked-directory"))
        linked_directory = self.root / "linked-plugin"
        create_symlink(
            self,
            target_directory,
            linked_directory,
            target_is_directory=True,
        )

        result = discover_plugin_manifests(self.root)

        self.assertEqual(result.discovered, ())
        self.assertEqual(len(result.errors), 1)
        error = result.errors[0]
        self.assertEqual(error.code, "symlink_directory")
        self.assertEqual(error.path, linked_directory)
        self.assertEqual(error.directory, linked_directory)

    def test_manifest_over_size_limit_is_rejected(self) -> None:
        manifest_path = write_manifest(
            self.root / "oversized",
            make_payload("oversized-plugin"),
        )
        self.assertGreater(manifest_path.stat().st_size, 32)

        result = discover_plugin_manifests(self.root, max_manifest_bytes=32)

        self.assertEqual(result.discovered, ())
        self.assertEqual(len(result.errors), 1)
        error = result.errors[0]
        self.assertEqual(error.code, "manifest_too_large")
        self.assertEqual(error.error_type, "ManifestSizeError")
        self.assertEqual(error.path, manifest_path)

    def test_custom_manifest_filename_is_configurable(self) -> None:
        custom_path = write_manifest(
            self.root / "plugin",
            make_payload("custom-filename"),
            filename="custom-plugin.json",
        )

        default_result = discover_plugin_manifests(self.root)
        custom_result = discover_plugin_manifests(
            self.root,
            manifest_filename="custom-plugin.json",
        )

        self.assertEqual(default_result.discovered, ())
        self.assertEqual(len(custom_result.discovered), 1)
        self.assertEqual(custom_result.discovered[0].source_path, custom_path)

    def test_manifest_filename_rejects_paths_outside_plugin_directory(self) -> None:
        invalid_names = (
            "../flowforge-plugin.json",
            "/tmp/flowforge-plugin.json",
            "nested/flowforge-plugin.json",
            "..",
            ".",
        )
        for invalid_name in invalid_names:
            with self.subTest(manifest_filename=invalid_name):
                with self.assertRaises(ValueError):
                    discover_plugin_manifests(
                        self.root,
                        manifest_filename=invalid_name,
                    )

    def test_strict_mode_raises_plugin_error_with_all_collected_errors(self) -> None:
        write_manifest(self.root / "a-bad-json", raw_text="{")
        write_manifest(self.root / "b-good", make_payload("good-plugin"))
        write_manifest(self.root / "c-bad-manifest", {"name": "Incomplete"})

        with self.assertRaises(PluginDiscoveryFailure) as caught:
            discover_plugin_manifests(self.root, strict=True)

        failure = caught.exception
        self.assertIsInstance(failure, PluginError)
        self.assertEqual(len(failure.errors), 2)
        self.assertEqual(
            [error.code for error in failure.errors],
            ["invalid_json", "invalid_manifest"],
        )
        self.assertEqual(
            [item.manifest.name for item in failure.result.discovered],
            ["good-plugin"],
        )
        self.assertEqual(failure.details["error_count"], 2)

    def test_strict_mode_returns_result_when_discovery_is_clean(self) -> None:
        write_manifest(self.root / "plugin", make_payload("clean-plugin"))

        result = discover_plugin_manifests(self.root, strict=True)

        self.assertTrue(result.ok)
        self.assertEqual([item.manifest.name for item in result.discovered], ["clean-plugin"])

    def test_discovery_order_is_deterministic_by_directory_name(self) -> None:
        write_manifest(self.root / "z-good", make_payload("zeta"))
        write_manifest(self.root / "a-bad", raw_text="{")
        write_manifest(self.root / "m-good", make_payload("mu"))
        write_manifest(self.root / "b-duplicate", make_payload("zeta"))

        first = discover_plugin_manifests(self.root)
        second = discover_plugin_manifests(self.root)

        self.assertEqual(first, second)
        self.assertEqual(
            [item.directory.name for item in first.discovered],
            ["b-duplicate", "m-good"],
        )
        self.assertEqual(
            [
                error.directory.name if error.directory is not None else ""
                for error in first.errors
            ],
            ["a-bad", "z-good"],
        )

    def test_non_regular_manifest_path_is_rejected(self) -> None:
        manifest_directory = self.root / "plugin" / DEFAULT_MANIFEST_FILENAME
        manifest_directory.mkdir(parents=True)

        result = discover_plugin_manifests(self.root)

        self.assertEqual(result.discovered, ())
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.errors[0].code, "manifest_not_regular_file")
        self.assertEqual(result.errors[0].path, manifest_directory)

    def test_discovery_never_executes_plugin_code(self) -> None:
        plugin_directory = self.root / "plugin"
        marker = self.root / "executed.txt"
        write_manifest(
            plugin_directory,
            make_payload("non-executing", entry_point="plugin_module:manifest"),
        )
        (plugin_directory / "plugin_module.py").write_text(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('executed', encoding='utf-8')\n"
            "manifest = object()\n",
            encoding="utf-8",
        )

        result = discover_plugin_manifests(self.root)

        self.assertEqual(len(result.discovered), 1)
        self.assertEqual(result.errors, ())
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()

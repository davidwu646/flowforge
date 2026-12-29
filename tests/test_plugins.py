"""Tests for plugin manifests, compatibility checks, and registry discovery."""

from __future__ import annotations

import json
import unittest
from collections.abc import Mapping
from typing import Any
from unittest.mock import patch

from flowforge.plugins import (
    KNOWN_CAPABILITIES,
    PluginConflictError,
    PluginDiscoveryResult,
    PluginError,
    PluginIncompatibleError,
    PluginManifest,
    PluginManifestError,
    PluginNotFoundError,
    PluginRegistry,
)


def make_manifest(name: str = "demo-plugin", **overrides: Any) -> PluginManifest:
    values: dict[str, Any] = {
        "name": name,
        "version": "1.2.3",
        "api_version": "1.0",
        "description": "Example plugin",
        "author": "FlowForge",
        "entry_point": "demo_plugin:manifest",
        "capabilities": frozenset({"network", "scheduler"}),
        "min_flowforge_version": "0.6.0",
    }
    values.update(overrides)
    return PluginManifest(**values)


class FakeEntryPoint:
    def __init__(self, name: str, value: str, loaded: object = None) -> None:
        self.name = name
        self.value = value
        self._loaded = loaded

    def load(self) -> object:
        if isinstance(self._loaded, BaseException):
            raise self._loaded
        return self._loaded


class LoadedPlugin:
    def __init__(self, manifest: PluginManifest, handler: object) -> None:
        self.manifest = manifest
        self.handler = handler


class PluginManifestTests(unittest.TestCase):
    def test_manifest_accepts_valid_fields_and_defaults(self) -> None:
        manifest = PluginManifest(
            name="http-tools-2",
            version="0.6.0-alpha.1+build.7",
            api_version="1.0",
            description="HTTP helpers",
            author="FlowForge",
            entry_point="flowforge_http.plugin:manifest",
        )

        self.assertEqual(manifest.name, "http-tools-2")
        self.assertEqual(manifest.capabilities, frozenset())
        self.assertIsNone(manifest.min_flowforge_version)
        self.assertEqual(KNOWN_CAPABILITIES, frozenset(
            {"network", "filesystem", "credentials", "subprocess", "scheduler"}
        ))

    def test_manifest_validates_each_field_with_field_level_details(self) -> None:
        invalid_cases: list[tuple[str, dict[str, Any], str]] = [
            ("uppercase_name", {"name": "DemoPlugin"}, "name"),
            ("underscore_name", {"name": "demo_plugin"}, "name"),
            ("leading_hyphen", {"name": "-demo"}, "name"),
            ("trailing_hyphen", {"name": "demo-"}, "name"),
            ("short_version", {"version": "1.2"}, "version"),
            ("prefixed_version", {"version": "v1.2.3"}, "version"),
            ("leading_zero_version", {"version": "01.2.3"}, "version"),
            ("short_api_version", {"api_version": "1"}, "api_version"),
            ("three_part_api_version", {"api_version": "1.0.0"}, "api_version"),
            ("invalid_entry_point", {"entry_point": "demo_plugin.manifest"}, "entry_point"),
            ("empty_entry_attr", {"entry_point": "demo_plugin:"}, "entry_point"),
            ("unknown_capability", {"capabilities": {"network", "gpu"}}, "capabilities"),
            ("capability_string", {"capabilities": "network"}, "capabilities"),
            ("non_string_description", {"description": 42}, "description"),
            ("non_string_author", {"author": None}, "author"),
            ("short_min_version", {"min_flowforge_version": "0.6"}, "min_flowforge_version"),
        ]
        for label, overrides, field_name in invalid_cases:
            with self.subTest(label=label):
                with self.assertRaises(PluginManifestError) as caught:
                    make_manifest(**overrides)
                self.assertIsInstance(caught.exception, PluginError)
                self.assertEqual(caught.exception.field, field_name)
                self.assertEqual(caught.exception.details["field"], field_name)

    def test_manifest_to_dict_and_from_dict_round_trip(self) -> None:
        manifest = make_manifest(
            capabilities=["scheduler", "network"],
            min_flowforge_version="0.6.0",
        )

        payload = manifest.to_dict()
        self.assertEqual(payload["capabilities"], ["network", "scheduler"])
        self.assertEqual(payload["min_flowforge_version"], "0.6.0")
        json.dumps(payload)

        self.assertEqual(PluginManifest.from_dict(payload), manifest)
        restored = PluginManifest.from_dict(
            {
                "name": "minimal",
                "version": "1.0.0",
                "api_version": "2.1",
                "description": "",
                "author": "A",
                "entry_point": "minimal:plugin",
            }
        )
        self.assertEqual(restored.capabilities, frozenset())
        self.assertIsNone(restored.min_flowforge_version)

    def test_manifest_from_dict_reports_schema_errors(self) -> None:
        valid = make_manifest().to_dict()
        cases: list[tuple[str, Mapping[str, Any], str]] = [
            ("not_mapping", [], "manifest"),
            ("missing_name", {k: v for k, v in valid.items() if k != "name"}, "name"),
            ("unknown_field", {**valid, "homepage": "https://example.test"}, "homepage"),
            ("bad_capability", {**valid, "capabilities": ["filesystem", "gpu"]}, "capabilities"),
        ]
        for label, payload, field_name in cases:
            with self.subTest(label=label):
                with self.assertRaises(PluginManifestError) as caught:
                    PluginManifest.from_dict(payload)
                self.assertEqual(caught.exception.details["field"], field_name)


class PluginCompatibilityTests(unittest.TestCase):
    def test_compatibility_matrix_checks_api_major_and_min_flowforge_version(self) -> None:
        manifest = make_manifest(
            api_version="1.0",
            min_flowforge_version="0.6.0",
        )
        cases = [
            ("equal_minimum", "0.6.0", "1.0", True),
            ("newer_host", "0.7.2", "1.0", True),
            ("same_api_major_newer_minor", "0.8.0", "1.4", True),
            ("prerelease_current", "0.6.0-rc.1", "1.0", False),
            ("build_metadata_current", "0.6.0+local", "1.0", True),
            ("too_old_host", "0.5.9", "1.0", False),
            ("new_api_major", "0.7.0", "2.0", False),
            ("old_api_major", "0.7.0", "0.9", False),
        ]
        for label, flowforge_version, sdk_api_version, expected in cases:
            with self.subTest(label=label):
                self.assertIs(
                    manifest.is_compatible(flowforge_version, sdk_api_version),
                    expected,
                )

    def test_manifest_without_minimum_version_only_requires_matching_api_major(self) -> None:
        manifest = make_manifest(api_version="3.2", min_flowforge_version=None)

        self.assertTrue(manifest.is_compatible("0.0.1", "3.0"))
        self.assertFalse(manifest.is_compatible("9.9.9", "4.0"))

    def test_invalid_compatibility_inputs_raise_manifest_errors(self) -> None:
        manifest = make_manifest()

        with self.assertRaises(PluginManifestError) as caught:
            manifest.is_compatible("0.6", "1.0")
        self.assertEqual(caught.exception.details["field"], "flowforge_version")

        with self.assertRaises(PluginManifestError) as caught:
            manifest.is_compatible("0.6.0", "1")
        self.assertEqual(caught.exception.details["field"], "sdk_api_version")

    def test_incompatible_error_belongs_to_plugin_hierarchy(self) -> None:
        error = PluginIncompatibleError(
            "demo-plugin",
            reason="api_version_mismatch",
            flowforge_version="0.6.0",
            sdk_api_version="2.0",
        )
        self.assertIsInstance(error, PluginError)
        self.assertEqual(error.details["name"], "demo-plugin")


class PluginRegistryTests(unittest.TestCase):
    def test_register_get_list_conflict_unregister_and_handlers(self) -> None:
        registry = PluginRegistry()
        zeta = make_manifest("zeta")
        alpha = make_manifest("alpha")
        handler = object()

        self.assertIs(registry.register(zeta, handler=handler), zeta)
        registry.register(alpha)

        self.assertEqual(registry.get("alpha"), alpha)
        self.assertIs(registry.get_handler("zeta"), handler)
        self.assertEqual([item.name for item in registry.list()], ["alpha", "zeta"])
        self.assertEqual(len(registry), 2)

        with self.assertRaises(PluginConflictError) as caught:
            registry.register(alpha)
        self.assertEqual(caught.exception.details["name"], "alpha")

        self.assertEqual(registry.unregister("zeta"), zeta)
        self.assertEqual([item.name for item in registry.list()], ["alpha"])
        with self.assertRaises(PluginNotFoundError):
            registry.get("zeta")
        with self.assertRaises(PluginNotFoundError):
            registry.unregister("zeta")

    def test_enable_disable_and_list_enabled(self) -> None:
        registry = PluginRegistry()
        for name in ("zeta", "alpha", "beta"):
            registry.register(make_manifest(name))

        self.assertEqual(
            [item.name for item in registry.list_enabled()],
            ["alpha", "beta", "zeta"],
        )
        registry.disable("beta")
        registry.disable("beta")
        self.assertEqual(
            [item.name for item in registry.list_enabled()],
            ["alpha", "zeta"],
        )
        registry.enable("beta")
        registry.enable("alpha")
        self.assertEqual(
            [item.name for item in registry.list_enabled()],
            ["alpha", "beta", "zeta"],
        )
        with self.assertRaises(PluginNotFoundError):
            registry.disable("missing")
        with self.assertRaises(PluginNotFoundError):
            registry.enable("missing")

    def test_discover_entry_points_registers_good_and_records_bad_ones(self) -> None:
        registry = PluginRegistry()
        mapping_manifest = make_manifest("mapping-plugin").to_dict()
        object_handler = object()
        object_plugin = LoadedPlugin(make_manifest("object-plugin"), object_handler)
        fake_entry_points = [
            FakeEntryPoint("zeta", "zeta:manifest", make_manifest("zeta")),
            FakeEntryPoint("broken-load", "broken:manifest", RuntimeError("import failed")),
            FakeEntryPoint("mapping-plugin", "mapping:manifest", mapping_manifest),
            FakeEntryPoint("object-plugin", "object:plugin", object_plugin),
            FakeEntryPoint("invalid", "invalid:manifest", {"name": "BAD"}),
            FakeEntryPoint("zeta", "zeta:duplicate", make_manifest("zeta")),
        ]

        with patch(
            "importlib.metadata.entry_points",
            return_value=fake_entry_points,
        ) as mocked_entry_points:
            result = registry.discover_entry_points()

        mocked_entry_points.assert_called_once_with(group="flowforge.plugins")
        self.assertIsInstance(result, PluginDiscoveryResult)
        discovered, errors = result
        self.assertIs(result.discovered, discovered)
        self.assertIs(result.errors, errors)
        self.assertEqual(discovered, result.plugins)
        self.assertEqual(
            [item.name for item in discovered],
            ["mapping-plugin", "object-plugin", "zeta"],
        )
        self.assertEqual(len(errors), 3)
        self.assertEqual(
            [item.error_type for item in errors],
            ["RuntimeError", "PluginManifestError", "PluginConflictError"],
        )
        self.assertEqual(errors[0].entry_point, "broken-load")
        self.assertEqual(errors[0].error, "import failed")
        self.assertEqual(registry.list(), discovered)
        self.assertIs(registry.get_handler("object-plugin"), object_handler)

    def test_discover_entry_points_supports_custom_group_and_empty_mapping(self) -> None:
        registry = PluginRegistry()

        with patch(
            "importlib.metadata.entry_points",
            return_value={"other.group": [FakeEntryPoint("demo", "demo:manifest", make_manifest())]},
        ) as mocked_entry_points:
            result = registry.discover_entry_points("other.group")

        mocked_entry_points.assert_called_once_with(group="other.group")
        self.assertEqual([item.name for item in result.discovered], ["demo-plugin"])
        self.assertEqual(result.errors, [])


if __name__ == "__main__":
    unittest.main()

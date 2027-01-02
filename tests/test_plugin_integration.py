"""End-to-end integration tests for the FlowForge plugin SDK."""

from __future__ import annotations

import importlib
import io
import json
import os
import re
import tempfile
import unittest
from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

import flowforge
import flowforge.plugins as plugins_pkg
from flowforge import ExecutionContext, NodeDefinition, WorkflowDefinition
from flowforge.plugins import (
    EXAMPLE_MANIFESTS,
    BundleContents,
    BundleError,
    GuardPolicy,
    IntegrityError,
    IntegrityReport,
    InvocationResult,
    LintReport,
    PermissionPolicy,
    PluginGuardError,
    PluginIncompatibleError,
    PluginInvocationGuard,
    PluginManifest,
    PluginNodeCatalog,
    PluginNodeSpec,
    PluginRegistry,
    SigningError,
    adapt_plugin_nodes,
    bundle_digest,
    compute_digest,
    compute_files_digest,
    csv_sum,
    evaluate_manifest,
    format_lint_report,
    json_pick,
    lint_manifest,
    main,
    make_manifest,
    pack_bundle,
    parse_signature,
    register_examples,
    register_plugin_nodes,
    scaffold_manifest,
    sign_manifest,
    text_stats,
    unpack_bundle,
    validate_key,
    verify_digest,
    verify_files_digest,
    verify_signature,
    verify_with_keys,
)

PLUGIN_SUBMODULES = (
    "adapter",
    "authoring",
    "bundle",
    "catalog",
    "cli",
    "config",
    "dependencies",
    "errors",
    "examples",
    "guard",
    "health",
    "hooks",
    "integrity",
    "lifecycle",
    "loader",
    "manifest",
    "migration",
    "observability",
    "permissions",
    "registry",
    "scaffold",
    "signing",
    "testing",
)

FALLBACK_PUBLIC_NAMES = {
    "authoring": (
        "LintReport",
        "format_lint_report",
        "lint_manifest",
        "scaffold_manifest",
    ),
    "cli": ("main",),
    "guard": (
        "GuardDecision",
        "GuardPolicy",
        "InvocationResult",
        "PluginGuardError",
        "PluginInvocationGuard",
    ),
}

SIGNING_KEY = b"0123456789abcdef"


def make_context(node_type: str, config: Mapping[str, Any]) -> ExecutionContext:
    node = NodeDefinition(id="node", type="action", config=dict(config))
    workflow = WorkflowDefinition(id="test-flow", nodes=(node,))
    return ExecutionContext(
        run_id="run-1",
        workflow=workflow,
        node=node,
        idempotency_key=f"test-flow:run-1:{node_type}",
    )


def to_plugin_manifest(scaffolded: Mapping[str, Any]) -> PluginManifest:
    return PluginManifest(
        name=scaffolded["name"],
        version=scaffolded["version"],
        api_version="1.0",
        description=scaffolded["description"],
        author="FlowForge",
        entry_point=scaffolded["entrypoint"],
        capabilities=frozenset({"filesystem"}),
        min_flowforge_version="0.6.0",
    )


class PluginSdkSurfaceTests(unittest.TestCase):
    def test_package_exports_all_submodule_public_api(self) -> None:
        self.assertEqual(len(plugins_pkg.__all__), len(set(plugins_pkg.__all__)))

        for name in plugins_pkg.__all__:
            self.assertTrue(
                hasattr(plugins_pkg, name),
                f"__all__ entry {name!r} is not importable",
            )

        for submodule_name in PLUGIN_SUBMODULES:
            module = importlib.import_module(
                f"flowforge.plugins.{submodule_name}"
            )
            public_names = getattr(module, "__all__", None)
            if public_names is None:
                public_names = FALLBACK_PUBLIC_NAMES[submodule_name]
            for name in public_names:
                self.assertIn(
                    name,
                    plugins_pkg.__all__,
                    f"{submodule_name}.{name} is missing from flowforge.plugins.__all__",
                )
                self.assertIs(
                    getattr(plugins_pkg, name),
                    getattr(module, name),
                    f"flowforge.plugins.{name} must re-export {submodule_name}.{name}",
                )

    def test_version_metadata_is_consistent(self) -> None:
        self.assertEqual(flowforge.__version__, "0.10.0")

        pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
        pyproject = pyproject_path.read_text(encoding="utf-8")
        match = re.search(r'^version = "([^"]+)"$', pyproject, re.MULTILINE)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), flowforge.__version__)


class AuthoringPipelineTests(unittest.TestCase):
    def test_scaffold_manifest_passes_lint(self) -> None:
        manifest = scaffold_manifest("text-tools", "  Text statistics plugin  ")

        self.assertEqual(
            manifest,
            {
                "name": "text-tools",
                "version": "0.1.0",
                "description": "Text statistics plugin",
                "entrypoint": "text_tools:plugin",
                "permissions": [],
            },
        )

        report = lint_manifest(manifest)
        self.assertIsInstance(report, LintReport)
        self.assertTrue(report.ok)
        self.assertEqual(report.errors, [])
        self.assertEqual(report.warnings, [])

        formatted = format_lint_report(report)
        self.assertIn("PASSED", formatted)
        self.assertIn("0 error(s), 0 warning(s)", formatted)
        self.assertIn("No issues found.", formatted)

    def test_lint_reports_errors_and_warnings(self) -> None:
        report = lint_manifest(
            {
                "name": "Bad_Name",
                "version": "1.2",
                "description": "x",
                "entrypoint": "module",
                "permissions": ["network", "teleport"],
            }
        )

        self.assertFalse(report.ok)
        self.assertTrue(any("name" in error for error in report.errors))
        self.assertTrue(any("version" in error for error in report.errors))
        self.assertTrue(any("description" in error for error in report.errors))
        self.assertTrue(any("entrypoint" in error for error in report.errors))
        self.assertTrue(any("teleport" in warning for warning in report.warnings))

        formatted = format_lint_report(report)
        self.assertIn("FAILED", formatted)
        self.assertIn("Errors:", formatted)
        self.assertIn("Warnings:", formatted)

    def test_scaffold_rejects_invalid_inputs(self) -> None:
        for bad_name in ("BadName", "bad_name", "-bad", "bad-"):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(ValueError):
                    scaffold_manifest(bad_name, "Valid description")

        with self.assertRaises(ValueError):
            scaffold_manifest("valid-name", "x")
        with self.assertRaises(ValueError):
            scaffold_manifest("valid-name", "x" * 281)
        with self.assertRaises(ValueError):
            scaffold_manifest("valid-name", 123)  # type: ignore[arg-type]


class SigningAndIntegrityTests(unittest.TestCase):
    def test_sign_and_verify_manifest_round_trip(self) -> None:
        manifest = scaffold_manifest("signed-plugin", "Signable plugin")

        signature = sign_manifest(manifest, SIGNING_KEY)
        version, digest = parse_signature(signature)
        self.assertEqual(version, "v1")
        self.assertEqual(len(digest), 64)
        self.assertTrue(verify_signature(manifest, signature, SIGNING_KEY))
        self.assertFalse(
            verify_signature(manifest, signature, b"fedcba9876543210")
        )

        tampered = dict(manifest, description="Tampered plugin")
        self.assertFalse(verify_signature(tampered, signature, SIGNING_KEY))

    def test_signature_supports_key_rotation_and_detects_tampering(self) -> None:
        manifest = scaffold_manifest("rotating-plugin", "Rotating key plugin")
        old_key = b"old-old-old-old!"
        new_key = b"new-new-new-new!"
        signature = sign_manifest(manifest, old_key)

        self.assertTrue(verify_with_keys(manifest, signature, [new_key, old_key]))
        self.assertFalse(verify_with_keys(manifest, signature, [new_key]))

        tampered = dict(manifest, version="0.2.0")
        self.assertFalse(
            verify_with_keys(tampered, signature, [old_key, new_key])
        )

    def test_signing_rejects_invalid_keys_and_signatures(self) -> None:
        manifest = scaffold_manifest("strict-plugin", "Strict signing plugin")

        with self.assertRaises(SigningError):
            sign_manifest(manifest, b"short")
        with self.assertRaises(SigningError):
            verify_signature(manifest, f"v1:{'0' * 64}", b"short-key")
        with self.assertRaises(SigningError):
            parse_signature(f"v2:{'0' * 64}")
        with self.assertRaises(SigningError):
            parse_signature("v1:not-hex")
        with self.assertRaises(SigningError):
            verify_with_keys(manifest, f"v1:{'0' * 64}", [])

        self.assertEqual(validate_key(SIGNING_KEY), SIGNING_KEY)

    def test_manifest_and_files_digest_verification(self) -> None:
        manifest = scaffold_manifest("digest-plugin", "Digest plugin")
        digest = compute_digest(manifest)
        self.assertEqual(len(digest), 64)

        report = verify_digest(manifest, digest)
        self.assertIsInstance(report, IntegrityReport)
        self.assertTrue(report.ok)
        self.assertTrue(bool(report))

        tampered = dict(manifest, version="9.9.9")
        mismatch = verify_digest(tampered, digest)
        self.assertFalse(mismatch.ok)
        self.assertFalse(bool(mismatch))
        self.assertEqual(mismatch.expected, digest)
        self.assertTrue(mismatch.errors)
        with self.assertRaises(IntegrityError):
            verify_digest(tampered, digest, raise_on_mismatch=True)

        files = {
            "text_tools.py": b"def plugin(): ...\n",
            "README.md": b"# text-tools\n",
        }
        files_digest = compute_files_digest(files)
        self.assertEqual(len(files_digest), 64)
        self.assertTrue(verify_files_digest(files, files_digest).ok)

        changed = dict(files, **{"text_tools.py": b"def plugin(): return 1\n"})
        self.assertFalse(verify_files_digest(changed, files_digest).ok)
        with self.assertRaises(IntegrityError):
            verify_files_digest(changed, files_digest, raise_on_mismatch=True)


class BundlePipelineTests(unittest.TestCase):
    def test_pack_and_unpack_bundle_round_trip(self) -> None:
        manifest = scaffold_manifest("bundle-plugin", "Bundle round trip plugin")
        files = {
            "bundle_plugin.py": b"def plugin(): ...\n",
            "README.md": b"# bundle-plugin\n",
            "tests/test_bundle_plugin.py": b"def test_ok(): assert True\n",
        }

        bundle = pack_bundle(manifest, files)
        self.assertIsInstance(bundle, bytes)
        self.assertEqual(pack_bundle(manifest, files), bundle)
        self.assertEqual(len(bundle_digest(bundle)), 64)

        contents = unpack_bundle(bundle)
        self.assertIsInstance(contents, BundleContents)
        self.assertEqual(contents.manifest, manifest)
        self.assertEqual(contents.files, files)

    def test_bundle_round_trip_preserves_signature_and_files_digest(self) -> None:
        manifest = scaffold_manifest("signed-bundle", "Signed bundle plugin")
        signature = sign_manifest(manifest, SIGNING_KEY)
        files = {
            "manifest.sig": signature.encode("utf-8"),
            "signed_bundle.py": b"PLUGIN = True\n",
        }

        contents = unpack_bundle(pack_bundle(manifest, files))
        unpacked_signature = contents.files["manifest.sig"].decode("utf-8")
        self.assertTrue(
            verify_signature(contents.manifest, unpacked_signature, SIGNING_KEY)
        )

        files_digest = compute_files_digest(files)
        self.assertTrue(verify_files_digest(contents.files, files_digest).ok)

        tampered_files = dict(contents.files, **{"signed_bundle.py": b"PLUGIN = False\n"})
        self.assertFalse(verify_files_digest(tampered_files, files_digest).ok)

    def test_bundle_rejects_unsafe_entries_and_limits(self) -> None:
        manifest = scaffold_manifest("safe-bundle", "Safe bundle plugin")

        with self.assertRaises(BundleError):
            pack_bundle(manifest, {})
        with self.assertRaises(BundleError):
            pack_bundle(manifest, {"manifest.json": b"{}"})
        with self.assertRaises(BundleError):
            pack_bundle(manifest, {"../escape.py": b"x"})
        with self.assertRaises(BundleError):
            pack_bundle(manifest, {"/absolute.py": b"x"})
        with self.assertRaises(BundleError):
            unpack_bundle(b"not a zip archive")

        bundle = pack_bundle(manifest, {"big.txt": b"0123456789"})
        with self.assertRaises(BundleError):
            unpack_bundle(bundle, max_file_bytes=4)
        with self.assertRaises(BundleError):
            unpack_bundle(bundle, max_total_bytes=8)


class ExampleNodesAndGuardTests(unittest.TestCase):
    def test_examples_registry_matches_manifest_metadata(self) -> None:
        handlers = register_examples()

        self.assertEqual(set(handlers), set(EXAMPLE_MANIFESTS))
        self.assertEqual(set(handlers), {"text_stats", "json_pick", "csv_sum"})
        for name, handler in handlers.items():
            self.assertTrue(callable(handler))
            metadata = EXAMPLE_MANIFESTS[name]
            self.assertEqual(metadata["name"], name)
            self.assertEqual(metadata["version"], "1.0.0")
            self.assertEqual(metadata["permissions"], [])

        self.assertEqual(
            text_stats("alpha beta\ngamma"),
            {"char_count": 16, "word_count": 3, "line_count": 2},
        )
        self.assertEqual(
            json_pick({"items": [{"name": "a"}, {"name": "b"}]}, "items.1.name"),
            "b",
        )
        self.assertEqual(csv_sum("name,amount\na,1\nb,2.5\n", "amount"), 3.5)

    def test_example_handlers_invoke_through_guard(self) -> None:
        guard = PluginInvocationGuard(
            GuardPolicy(
                max_input_bytes=1024,
                timeout_seconds=5.0,
                allowed_permissions=frozenset({"filesystem"}),
            )
        )
        handlers = register_examples()

        text_payload = "hello flowforge\nplugin sdk"
        text_result = guard.invoke(
            handlers["text_stats"],
            text_payload,
            enabled=True,
            permissions={"filesystem"},
            healthy=True,
            payload=text_payload,
        )
        self.assertIsInstance(text_result, InvocationResult)
        self.assertTrue(text_result.decision.allowed)
        self.assertEqual(
            text_result.value,
            {"char_count": 26, "word_count": 4, "line_count": 2},
        )

        json_payload = json.dumps({"items": [{"name": "alpha"}, {"name": "beta"}]})
        json_result = guard.invoke(
            handlers["json_pick"],
            json_payload,
            "items.1.name",
            enabled=True,
            permissions={"filesystem"},
            healthy=True,
            payload=json_payload,
        )
        self.assertEqual(json_result.value, "beta")

        csv_payload = "item,price\napple,1.5\npear,2.5\n"
        csv_result = guard.invoke(
            handlers["csv_sum"],
            csv_payload,
            "price",
            enabled=True,
            permissions={"filesystem"},
            healthy=True,
            payload=csv_payload,
        )
        self.assertEqual(csv_result.value, 4.0)

    def test_guard_blocks_disallowed_invocations(self) -> None:
        guard = PluginInvocationGuard(
            GuardPolicy(
                max_input_bytes=8,
                timeout_seconds=1.0,
                allowed_permissions=frozenset({"network"}),
            )
        )

        decision = guard.check(
            enabled=False,
            permissions=("filesystem",),
            healthy=False,
            payload="0123456789",
        )
        self.assertFalse(decision.allowed)
        reasons = "; ".join(decision.reasons)
        self.assertIn("disabled", reasons)
        self.assertIn("permissions not allowed", reasons)
        self.assertIn("unhealthy", reasons)
        self.assertIn("payload too large", reasons)

        with self.assertRaises(PluginGuardError) as blocked:
            guard.invoke(
                lambda: "never",
                enabled=False,
                permissions={"network"},
                healthy=True,
                payload="ok",
            )
        self.assertTrue(any("disabled" in reason for reason in blocked.exception.reasons))

        readings = iter((0.0, 2.0))
        timed = PluginInvocationGuard(
            GuardPolicy(timeout_seconds=1.0),
            clock=lambda: next(readings),
        )
        with self.assertRaises(PluginGuardError) as timeout:
            timed.invoke(
                lambda: "slow",
                enabled=True,
                permissions=(),
                healthy=True,
                payload=None,
            )
        self.assertTrue(
            any("timed out" in reason for reason in timeout.exception.reasons)
        )

    def test_example_nodes_register_and_invoke_through_guard(self) -> None:
        scaffolded = scaffold_manifest("text-tools", "Text statistics plugin")
        manifest = to_plugin_manifest(scaffolded)
        registry = PluginRegistry()
        registry.register(manifest)
        catalog = PluginNodeCatalog()

        def text_stats_node(context: ExecutionContext) -> dict[str, int]:
            return text_stats(context.config["text"])

        def json_pick_node(context: ExecutionContext) -> dict[str, Any]:
            return {
                "value": json_pick(context.config["data"], context.config["path"])
            }

        specs = [
            PluginNodeSpec(
                node_type="text-tools.text_stats",
                display_name="Text Stats",
                description="Count characters, words, and lines.",
                parameters_schema={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
                handler=text_stats_node,
            ),
            PluginNodeSpec(
                node_type="text-tools.json_pick",
                display_name="JSON Pick",
                description="Select a value from JSON by dotted path.",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "data": {"type": ["object", "array", "string"]},
                        "path": {"type": "string"},
                    },
                    "required": ["data", "path"],
                },
                handler=json_pick_node,
            ),
        ]

        adapted = adapt_plugin_nodes(manifest, specs)
        self.assertEqual(
            [entry.node_type for entry in adapted],
            ["text-tools.text_stats", "text-tools.json_pick"],
        )
        registered = register_plugin_nodes(registry, catalog, manifest, specs)
        self.assertEqual(
            [entry.node_type for entry in registered],
            ["text-tools.text_stats", "text-tools.json_pick"],
        )
        self.assertTrue(catalog.contains("text-tools.text_stats"))
        self.assertTrue(catalog.contains("text-tools.json_pick"))

        guard = PluginInvocationGuard(
            GuardPolicy(
                allowed_permissions=frozenset({"filesystem"}),
                timeout_seconds=5.0,
            )
        )
        context = make_context("text-tools.text_stats", {"text": "hello flowforge"})
        result = guard.invoke(
            registered[0].handler,
            context,
            enabled=True,
            permissions=manifest.capabilities,
            healthy=True,
            payload=json.dumps(dict(context.config)).encode("utf-8"),
        )
        self.assertTrue(result.decision.allowed)
        self.assertEqual(
            result.value,
            {"char_count": 15, "word_count": 2, "line_count": 1},
        )

    def test_register_plugin_nodes_rejects_incompatible_host(self) -> None:
        manifest = make_manifest("compat-demo")
        registry = PluginRegistry()
        registry.register(manifest)
        catalog = PluginNodeCatalog()
        spec = PluginNodeSpec(
            node_type="compat-demo.echo",
            display_name="Echo",
            description="Return a static result.",
            parameters_schema={"type": "object", "properties": {}},
            handler=lambda context: {"ok": True},
        )

        with self.assertRaises(PluginIncompatibleError):
            register_plugin_nodes(
                registry,
                catalog,
                manifest,
                [spec],
                flowforge_version="0.5.0",
            )
        self.assertNotIn("compat-demo.echo", catalog)


class PermissionsAndCliTests(unittest.TestCase):
    def test_permission_evaluation_follows_least_privilege(self) -> None:
        manifest = make_manifest(
            "permission-demo",
            capabilities={"network", "filesystem"},
        )

        default_evaluation = evaluate_manifest(manifest)
        self.assertFalse(default_evaluation.is_fully_granted)
        self.assertEqual(
            default_evaluation.missing,
            frozenset({"network", "filesystem"}),
        )
        self.assertEqual(default_evaluation.granted, frozenset())

        partial = evaluate_manifest(
            manifest,
            PermissionPolicy(grants={"permission-demo": {"network"}}),
        )
        self.assertFalse(partial.is_fully_granted)
        self.assertEqual(partial.granted, frozenset({"network"}))
        self.assertEqual(partial.missing, frozenset({"filesystem"}))
        self.assertTrue(partial.decision_for("network").allowed)

        full = evaluate_manifest(
            manifest,
            PermissionPolicy(
                grants={"permission-demo": {"network", "filesystem"}}
            ),
        )
        self.assertTrue(full.is_fully_granted)

        denied = evaluate_manifest(
            manifest,
            PermissionPolicy(
                grants={"permission-demo": {"network"}},
                denials={"permission-demo": {"network"}},
            ),
        )
        self.assertEqual(denied.denied, frozenset({"network"}))
        self.assertFalse(denied.decision_for("network").allowed)

    def test_plugin_cli_authoring_round_trip(self) -> None:
        key_text = SIGNING_KEY.decode("utf-8")
        with tempfile.TemporaryDirectory() as temp_dir:
            manifest_path = Path(temp_dir) / "plugin.json"
            manifest = scaffold_manifest("cli-plugin", "CLI plugin manifest")
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                lint_code = main(["lint", str(manifest_path)])
            self.assertEqual(lint_code, 0)
            self.assertIn("PASSED", stdout.getvalue())
            self.assertEqual(stderr.getvalue(), "")

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                digest_code = main(["digest", str(manifest_path)])
            self.assertEqual(digest_code, 0)
            self.assertEqual(stdout.getvalue().strip(), compute_digest(manifest))

            with patch.dict(
                os.environ,
                {"FLOWFORGE_PLUGIN_KEY": key_text},
            ):
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    sign_code = main(
                        [
                            "sign",
                            str(manifest_path),
                            "--key-env",
                            "FLOWFORGE_PLUGIN_KEY",
                        ]
                    )
                self.assertEqual(sign_code, 0)
                signature = stdout.getvalue().strip()
                self.assertTrue(
                    verify_signature(manifest, signature, SIGNING_KEY)
                )

                stdout = io.StringIO()
                stderr = io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    verify_code = main(
                        [
                            "verify",
                            str(manifest_path),
                            "--signature",
                            signature,
                            "--key-env",
                            "FLOWFORGE_PLUGIN_KEY",
                        ]
                    )
                self.assertEqual(verify_code, 0)
                self.assertEqual(stderr.getvalue(), "")

                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    bad_code = main(
                        [
                            "verify",
                            str(manifest_path),
                            "--signature",
                            f"v1:{'0' * 64}",
                            "--key-env",
                            "FLOWFORGE_PLUGIN_KEY",
                        ]
                    )
                self.assertEqual(bad_code, 1)
                self.assertIn("verification failed", stderr.getvalue())

    def test_full_plugin_sdk_pipeline(self) -> None:
        scaffolded = scaffold_manifest(
            "e2e-plugin",
            "End-to-end plugin SDK pipeline",
        )
        report = lint_manifest(scaffolded)
        self.assertTrue(report.ok)

        signature = sign_manifest(scaffolded, SIGNING_KEY)
        self.assertTrue(verify_signature(scaffolded, signature, SIGNING_KEY))

        files = {
            "manifest.sig": signature.encode("utf-8"),
            "e2e_plugin.py": b"def text_stats_node(context):\n    return {}\n",
        }
        bundle = pack_bundle(scaffolded, files)
        contents = unpack_bundle(bundle)
        self.assertEqual(contents.manifest, scaffolded)
        self.assertEqual(
            bundle_digest(bundle),
            bundle_digest(pack_bundle(scaffolded, files)),
        )
        self.assertTrue(
            verify_signature(
                contents.manifest,
                contents.files["manifest.sig"].decode("utf-8"),
                SIGNING_KEY,
            )
        )
        files_digest = compute_files_digest(files)
        self.assertTrue(verify_files_digest(contents.files, files_digest).ok)

        manifest = to_plugin_manifest(contents.manifest)
        registry = PluginRegistry()
        registry.register(manifest)
        catalog = PluginNodeCatalog()

        def text_stats_node(context: ExecutionContext) -> dict[str, int]:
            return text_stats(context.config["text"])

        spec = PluginNodeSpec(
            node_type="e2e-plugin.text_stats",
            display_name="Text Stats",
            description="Count characters, words, and lines.",
            parameters_schema={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
            handler=text_stats_node,
        )
        registered = register_plugin_nodes(
            registry,
            catalog,
            manifest,
            [spec],
        )

        guard = PluginInvocationGuard(
            GuardPolicy(
                allowed_permissions=frozenset({"filesystem"}),
                timeout_seconds=5.0,
            )
        )
        context = make_context(
            "e2e-plugin.text_stats",
            {"text": "hello flowforge"},
        )
        result = guard.invoke(
            registered[0].handler,
            context,
            enabled=True,
            permissions=manifest.capabilities,
            healthy=True,
            payload=json.dumps(dict(context.config)).encode("utf-8"),
        )
        self.assertTrue(result.decision.allowed)
        self.assertEqual(
            result.value,
            {"char_count": 15, "word_count": 2, "line_count": 1},
        )


if __name__ == "__main__":
    unittest.main()

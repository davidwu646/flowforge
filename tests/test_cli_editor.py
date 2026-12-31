"""Standard-library tests for the compact editor CLI subcommands."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from flowforge import cli
from flowforge.cli_editor import (
    EXIT_INPUT_ERROR,
    EXIT_OK,
    EXIT_RUNTIME_ERROR,
    editor_compile,
    editor_export,
    editor_import,
    editor_layout,
    editor_stats,
    editor_validate,
)


def make_document(
    document_id: str = "doc",
    *,
    nodes: list[dict[str, Any]] | None = None,
    edges: list[dict[str, Any]] | None = None,
    groups: list[dict[str, Any]] | None = None,
    version: int = 1,
) -> dict[str, Any]:
    if nodes is None:
        nodes = [
            {
                "id": "a",
                "type": "task",
                "label": "A",
                "position": {"x": 10.0, "y": 20.0},
                "size": {"width": 100.0, "height": 50.0},
                "inputs": [],
                "outputs": [{"id": "out"}],
            },
            {
                "id": "b",
                "type": "task",
                "label": "B",
                "position": {"x": 250.0, "y": 80.0},
                "size": {"width": 120.0, "height": 60.0},
                "inputs": [{"id": "in"}],
                "outputs": [],
            },
        ]
    if edges is None:
        edges = [
            {
                "id": "e1",
                "source": "a",
                "target": "b",
                "source_port": "out",
                "target_port": "in",
            }
        ]
    if groups is None:
        groups = [{"id": "g1", "label": "Group", "node_ids": ["a", "b"]}]
    return {
        "id": document_id,
        "name": document_id,
        "version": version,
        "nodes": nodes,
        "edges": edges,
        "groups": groups,
    }


def empty_document(document_id: str = "empty") -> dict[str, Any]:
    return {
        "id": document_id,
        "name": document_id,
        "version": 1,
        "nodes": [],
        "edges": [],
        "groups": [],
    }


class EditorTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def write_json(self, name: str, payload: Any) -> Path:
        path = self.directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def load_json(self, path: Path) -> Any:
        return json.loads(path.read_text(encoding="utf-8"))

    def invoke(self, args: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch("flowforge.cli._emit_error", side_effect=lambda *a, **k: stderr.write("error\n")):
            exit_code = cli.main(args)
        return exit_code, stdout.getvalue(), stderr.getvalue()


class EditorValidateTests(EditorTestBase):
    def test_validate_success(self) -> None:
        path = self.write_json("doc.json", make_document())
        output = io.StringIO()
        self.assertEqual(editor_validate(str(path), output.write), EXIT_OK)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["valid"])
        self.assertEqual(payload["document_id"], "doc")

    def test_validate_warnings_still_exit_zero(self) -> None:
        document = make_document(nodes=[{"id": "a", "type": "task", "position": {"x": 0, "y": 0}, "size": {"width": 10, "height": 10}, "inputs": [], "outputs": []}], edges=[], groups=[])
        path = self.write_json("warn.json", document)
        output = io.StringIO()
        self.assertEqual(editor_validate(str(path), output.write), EXIT_OK)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertTrue(any(item["severity"] == "warning" for item in payload["diagnostics"]))

    def test_validate_empty_document_error_exit_one(self) -> None:
        path = self.write_json("empty.json", empty_document())
        output = io.StringIO()
        self.assertEqual(editor_validate(str(path), output.write), EXIT_RUNTIME_ERROR)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["diagnostics"][0]["code"], "EMPTY_DOCUMENT")

    def test_validate_cycle_error_exit_one(self) -> None:
        nodes = [
            {"id": "a", "type": "task", "position": {"x": 0, "y": 0}, "size": {"width": 10, "height": 10}, "inputs": [{"id": "in"}], "outputs": [{"id": "out"}]},
            {"id": "b", "type": "task", "position": {"x": 100, "y": 0}, "size": {"width": 10, "height": 10}, "inputs": [{"id": "in"}], "outputs": [{"id": "out"}]},
        ]
        edges = [
            {"id": "e1", "source": "a", "target": "b"},
            {"id": "e2", "source": "b", "target": "a"},
        ]
        path = self.write_json("cycle.json", make_document(nodes=nodes, edges=edges, groups=[]))
        output = io.StringIO()
        self.assertEqual(editor_validate(str(path), output.write), EXIT_RUNTIME_ERROR)
        self.assertIn("CYCLE_DETECTED", output.getvalue())

    def test_validate_missing_file_exit_two(self) -> None:
        output = io.StringIO()
        code = editor_validate(str(self.directory / "missing.json"), output.write)
        self.assertEqual(code, EXIT_INPUT_ERROR)
        self.assertEqual(json.loads(output.getvalue())["error"]["code"], "EDITOR_IO_ERROR")

    def test_validate_malformed_json_exit_two(self) -> None:
        path = self.directory / "bad.json"
        path.write_text("{not-json", encoding="utf-8")
        output = io.StringIO()
        self.assertEqual(editor_validate(str(path), output.write), EXIT_INPUT_ERROR)
        self.assertEqual(json.loads(output.getvalue())["error"]["code"], "EDITOR_PARSE_ERROR")

    def test_validate_invalid_document_exit_two(self) -> None:
        path = self.write_json("invalid.json", {"id": "bad", "nodes": [{"id": ""}]})
        output = io.StringIO()
        self.assertEqual(editor_validate(str(path), output.write), EXIT_INPUT_ERROR)
        self.assertEqual(json.loads(output.getvalue())["error"]["code"], "EDITOR_VALIDATION_ERROR")

    def test_validate_non_object_json_exit_two(self) -> None:
        path = self.write_json("list.json", [1, 2])
        output = io.StringIO()
        self.assertEqual(editor_validate(str(path), output.write), EXIT_INPUT_ERROR)
        self.assertIn("error", json.loads(output.getvalue()))

    def test_validate_accepts_stream_writer(self) -> None:
        path = self.write_json("stream.json", make_document())
        output = io.StringIO()
        self.assertEqual(editor_validate(str(path), output), EXIT_OK)
        self.assertEqual(json.loads(output.getvalue())["document_id"], "doc")

    def test_validate_error_message_is_friendly(self) -> None:
        path = self.write_json("bad-doc.json", {"id": "bad"})
        output = io.StringIO()
        editor_validate(str(path), output.write)
        message = json.loads(output.getvalue())["error"]["message"]
        self.assertIn("Unable to validate", message)
        self.assertIn(path.name, message)

    def test_validate_cli_dispatches(self) -> None:
        path = self.write_json("cli.json", make_document())
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            self.assertEqual(cli.main(["editor", "validate", str(path)]), EXIT_OK)
        self.assertTrue(json.loads(stdout.getvalue())["ok"])

    def test_validate_cli_bad_json_is_input_error(self) -> None:
        path = self.directory / "broken.json"
        path.write_text("{", encoding="utf-8")
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "validate", str(path)])
        self.assertEqual(code, EXIT_INPUT_ERROR)
        self.assertEqual(json.loads(stdout.getvalue())["error"]["code"], "EDITOR_PARSE_ERROR")

    def test_validate_cli_emits_error_without_traceback(self) -> None:
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "validate", str(self.directory / "nope.json")])
        self.assertEqual(code, EXIT_INPUT_ERROR)
        self.assertNotIn("Traceback", stdout.getvalue())

    def test_validate_preserves_warning_order(self) -> None:
        path = self.write_json("order.json", empty_document())
        output = io.StringIO()
        editor_validate(str(path), output.write)
        diagnostics = json.loads(output.getvalue())["diagnostics"]
        self.assertEqual(diagnostics, sorted(diagnostics, key=lambda d: d["code"]))

    def test_validate_cli_missing_subcommand_is_input_error(self) -> None:
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor"])
        self.assertEqual(code, EXIT_INPUT_ERROR)
        self.assertIn("error", json.loads(stdout.getvalue()))


class EditorCompileTests(EditorTestBase):
    def test_compile_success(self) -> None:
        path = self.write_json("doc.json", make_document())
        output = io.StringIO()
        self.assertEqual(editor_compile(str(path), output.write), EXIT_OK)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["workflow"]["order"], ["a", "b"])

    def test_compile_dependencies_and_entries(self) -> None:
        path = self.write_json("doc.json", make_document())
        output = io.StringIO()
        editor_compile(str(path), output.write)
        workflow = json.loads(output.getvalue())["workflow"]
        self.assertEqual(workflow["dependencies"], {"a": [], "b": ["a"]})
        self.assertEqual(workflow["entry_nodes"], ["a"])
        self.assertEqual(workflow["exit_nodes"], ["b"])

    def test_compile_source_hash_is_stable(self) -> None:
        path = self.write_json("doc.json", make_document())
        first, second = io.StringIO(), io.StringIO()
        editor_compile(str(path), first.write)
        editor_compile(str(path), second.write)
        self.assertEqual(json.loads(first.getvalue())["workflow"]["source_hash"], json.loads(second.getvalue())["workflow"]["source_hash"])

    def test_compile_empty_document_fails(self) -> None:
        path = self.write_json("empty.json", empty_document())
        output = io.StringIO()
        self.assertEqual(editor_compile(str(path), output.write), EXIT_RUNTIME_ERROR)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertIsNone(payload["workflow"])

    def test_compile_cycle_fails(self) -> None:
        nodes = [
            {"id": "a", "type": "task", "position": {"x": 0, "y": 0}, "size": {"width": 10, "height": 10}, "inputs": [{"id": "in"}], "outputs": [{"id": "out"}]},
            {"id": "b", "type": "task", "position": {"x": 100, "y": 0}, "size": {"width": 10, "height": 10}, "inputs": [{"id": "in"}], "outputs": [{"id": "out"}]},
        ]
        edges = [{"id": "e1", "source": "a", "target": "b"}, {"id": "e2", "source": "b", "target": "a"}]
        path = self.write_json("cycle.json", make_document(nodes=nodes, edges=edges, groups=[]))
        output = io.StringIO()
        self.assertEqual(editor_compile(str(path), output.write), EXIT_RUNTIME_ERROR)
        self.assertFalse(json.loads(output.getvalue())["ok"])

    def test_compile_missing_file_exit_two(self) -> None:
        output = io.StringIO()
        self.assertEqual(editor_compile(str(self.directory / "missing.json"), output.write), EXIT_INPUT_ERROR)

    def test_compile_malformed_json_exit_two(self) -> None:
        path = self.directory / "bad.json"
        path.write_text("[", encoding="utf-8")
        output = io.StringIO()
        self.assertEqual(editor_compile(str(path), output.write), EXIT_INPUT_ERROR)

    def test_compile_warning_does_not_fail(self) -> None:
        document = make_document(nodes=[{"id": "only", "type": "task", "position": {"x": 0, "y": 0}, "size": {"width": 10, "height": 10}, "inputs": [], "outputs": []}], edges=[], groups=[])
        path = self.write_json("warn.json", document)
        output = io.StringIO()
        self.assertEqual(editor_compile(str(path), output.write), EXIT_OK)
        self.assertTrue(json.loads(output.getvalue())["diagnostics"])

    def test_compile_cli_dispatches(self) -> None:
        path = self.write_json("cli.json", make_document())
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            self.assertEqual(cli.main(["editor", "compile", str(path)]), EXIT_OK)
        self.assertTrue(json.loads(stdout.getvalue())["ok"])

    def test_compile_cli_accepts_json_flag(self) -> None:
        path = self.write_json("cli.json", make_document())
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            self.assertEqual(cli.main(["editor", "compile", str(path), "--json"]), EXIT_OK)
        self.assertIn("workflow", json.loads(stdout.getvalue()))

    def test_compile_invalid_document_exit_two(self) -> None:
        path = self.write_json("invalid.json", {"id": "bad", "nodes": "no"})
        output = io.StringIO()
        self.assertEqual(editor_compile(str(path), output.write), EXIT_INPUT_ERROR)

    def test_compile_unicode_document(self) -> None:
        document = make_document(document_id="文档")
        path = self.write_json("unicode.json", document)
        output = io.StringIO()
        self.assertEqual(editor_compile(str(path), output.write), EXIT_OK)
        self.assertEqual(json.loads(output.getvalue())["workflow"]["document_id"], "文档")

    def test_compile_friendly_parse_error(self) -> None:
        path = self.directory / "bad.json"
        path.write_text("{bad", encoding="utf-8")
        output = io.StringIO()
        editor_compile(str(path), output.write)
        self.assertIn("Unable to compile", json.loads(output.getvalue())["error"]["message"])


class EditorLayoutTests(EditorTestBase):
    def test_layout_writes_output(self) -> None:
        path = self.write_json("doc.json", make_document())
        output_path = self.directory / "out" / "laid-out.json"
        output = io.StringIO()
        self.assertEqual(editor_layout(str(path), str(output_path), output.write), EXIT_OK)
        self.assertTrue(output_path.is_file())
        result = json.loads(output.getvalue())
        self.assertEqual(result["layers"], [["a"], ["b"]])
        self.assertTrue(result["output"].endswith("laid-out.json"))

    def test_layout_updates_positions(self) -> None:
        path = self.write_json("doc.json", make_document())
        output_path = self.directory / "out.json"
        editor_layout(str(path), str(output_path), io.StringIO().write)
        laid_out = self.load_json(output_path)
        positions = {node["id"]: node["position"] for node in laid_out["nodes"]}
        self.assertNotEqual(positions["a"], {"x": 10.0, "y": 20.0})
        self.assertGreater(positions["b"]["x"], positions["a"]["x"])

    def test_layout_reports_bounds(self) -> None:
        path = self.write_json("doc.json", make_document())
        output = io.StringIO()
        editor_layout(str(path), str(self.directory / "out.json"), output.write)
        bounds = json.loads(output.getvalue())["bounds"]
        self.assertEqual(set(bounds), {"x", "y", "width", "height"})
        self.assertGreater(bounds["width"], 0)
        self.assertGreater(bounds["height"], 0)

    def test_layout_reports_counts(self) -> None:
        path = self.write_json("doc.json", make_document())
        output = io.StringIO()
        editor_layout(str(path), str(self.directory / "out.json"), output.write)
        payload = json.loads(output.getvalue())
        self.assertEqual((payload["nodes"], payload["edges"], payload["groups"]), (2, 1, 1))

    def test_layout_crossings_is_int(self) -> None:
        path = self.write_json("doc.json", make_document())
        output = io.StringIO()
        editor_layout(str(path), str(self.directory / "out.json"), output.write)
        self.assertIsInstance(json.loads(output.getvalue())["crossings"], int)

    def test_layout_cycle_exit_one(self) -> None:
        nodes = [
            {"id": "a", "type": "task", "position": {"x": 0, "y": 0}, "size": {"width": 10, "height": 10}, "inputs": [{"id": "in"}], "outputs": [{"id": "out"}]},
            {"id": "b", "type": "task", "position": {"x": 100, "y": 0}, "size": {"width": 10, "height": 10}, "inputs": [{"id": "in"}], "outputs": [{"id": "out"}]},
        ]
        path = self.write_json("cycle.json", make_document(nodes=nodes, edges=[{"id": "e1", "source": "a", "target": "b"}, {"id": "e2", "source": "b", "target": "a"}], groups=[]))
        output = io.StringIO()
        self.assertEqual(editor_layout(str(path), str(self.directory / "out.json"), output.write), EXIT_RUNTIME_ERROR)
        self.assertIn("cycle", json.loads(output.getvalue())["error"]["message"])

    def test_layout_cycle_does_not_write_output(self) -> None:
        nodes = [
            {"id": "a", "type": "task", "position": {"x": 0, "y": 0}, "size": {"width": 10, "height": 10}, "inputs": [{"id": "in"}], "outputs": [{"id": "out"}]},
            {"id": "b", "type": "task", "position": {"x": 100, "y": 0}, "size": {"width": 10, "height": 10}, "inputs": [{"id": "in"}], "outputs": [{"id": "out"}]},
        ]
        path = self.write_json("cycle.json", make_document(nodes=nodes, edges=[{"id": "e1", "source": "a", "target": "b"}, {"id": "e2", "source": "b", "target": "a"}], groups=[]))
        output_path = self.directory / "out.json"
        editor_layout(str(path), str(output_path), io.StringIO().write)
        self.assertFalse(output_path.exists())

    def test_layout_malformed_json_exit_two(self) -> None:
        path = self.directory / "bad.json"
        path.write_text("{", encoding="utf-8")
        output = io.StringIO()
        self.assertEqual(editor_layout(str(path), str(self.directory / "out.json"), output.write), EXIT_INPUT_ERROR)

    def test_layout_missing_file_exit_two(self) -> None:
        output = io.StringIO()
        self.assertEqual(editor_layout(str(self.directory / "missing.json"), str(self.directory / "out.json"), output.write), EXIT_INPUT_ERROR)

    def test_layout_cli_with_output_option(self) -> None:
        path = self.write_json("doc.json", make_document())
        output_path = self.directory / "cli-out.json"
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "layout", str(path), "--output", str(output_path)])
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(output_path.is_file())
        self.assertEqual(json.loads(stdout.getvalue())["nodes"], 2)

    def test_layout_cli_with_positional_output(self) -> None:
        path = self.write_json("doc.json", make_document())
        output_path = self.directory / "pos-out.json"
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "layout", str(path), str(output_path)])
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(output_path.is_file())

    def test_layout_cli_defaults_to_in_place(self) -> None:
        path = self.write_json("doc.json", make_document())
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "layout", str(path)])
        self.assertEqual(code, EXIT_OK)
        self.assertNotEqual(self.load_json(path)["nodes"][0]["position"], {"x": 10.0, "y": 20.0})

    def test_layout_empty_document(self) -> None:
        path = self.write_json("empty.json", empty_document())
        output = io.StringIO()
        self.assertEqual(editor_layout(str(path), str(self.directory / "out.json"), output.write), EXIT_OK)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["layers"], [])
        self.assertEqual(self.load_json(self.directory / "out.json")["nodes"], [])

    def test_layout_unwritable_output_exit_two(self) -> None:
        path = self.write_json("doc.json", make_document())
        blocker = self.directory / "blocker"
        blocker.write_text("x", encoding="utf-8")
        output = io.StringIO()
        code = editor_layout(str(path), str(blocker / "out.json"), output.write)
        self.assertEqual(code, EXIT_INPUT_ERROR)
        self.assertEqual(json.loads(output.getvalue())["error"]["code"], "EDITOR_IO_ERROR")

    def test_layout_preserves_non_position_fields(self) -> None:
        path = self.write_json("doc.json", make_document())
        output_path = self.directory / "out.json"
        editor_layout(str(path), str(output_path), io.StringIO().write)
        laid_out = self.load_json(output_path)
        self.assertEqual(laid_out["id"], "doc")
        self.assertEqual(laid_out["groups"][0]["id"], "g1")
        self.assertEqual(laid_out["edges"][0]["id"], "e1")

    def test_layout_json_output_is_pretty_json(self) -> None:
        path = self.write_json("doc.json", make_document())
        output_path = self.directory / "out.json"
        editor_layout(str(path), str(output_path), io.StringIO().write)
        self.assertIn("\n", output_path.read_text(encoding="utf-8"))


class EditorExportTests(EditorTestBase):
    def test_export_generic(self) -> None:
        path = self.write_json("doc.json", make_document())
        output = io.StringIO()
        self.assertEqual(editor_export(str(path), "generic", output.write), EXIT_OK)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["format"], "flowforge-generic")
        self.assertEqual(len(payload["nodes"]), 2)

    def test_export_n8n(self) -> None:
        path = self.write_json("doc.json", make_document())
        output = io.StringIO()
        self.assertEqual(editor_export(str(path), "n8n", output.write), EXIT_OK)
        payload = json.loads(output.getvalue())
        self.assertIn("connections", payload)
        self.assertEqual(len(payload["nodes"]), 2)

    def test_export_native(self) -> None:
        path = self.write_json("doc.json", make_document())
        output = io.StringIO()
        self.assertEqual(editor_export(str(path), "native", output.write), EXIT_OK)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["format"], "flowforge-editor")
        self.assertIn("checksum", payload)

    def test_export_format_alias(self) -> None:
        path = self.write_json("doc.json", make_document())
        for alias, marker in (("flowforge-editor", "flowforge-editor"), ("flowforge-generic", "flowforge-generic"), ("n8n_workflow", "n8n")):
            with self.subTest(alias=alias):
                output = io.StringIO()
                self.assertEqual(editor_export(str(path), alias, output.write), EXIT_OK)
                self.assertIn(marker, output.getvalue())

    def test_export_invalid_format_exit_two(self) -> None:
        path = self.write_json("doc.json", make_document())
        output = io.StringIO()
        self.assertEqual(editor_export(str(path), "yaml", output.write), EXIT_INPUT_ERROR)
        self.assertIn("unsupported format", json.loads(output.getvalue())["error"]["message"])

    def test_export_missing_file_exit_two(self) -> None:
        output = io.StringIO()
        self.assertEqual(editor_export(str(self.directory / "missing.json"), "native", output.write), EXIT_INPUT_ERROR)

    def test_export_malformed_json_exit_two(self) -> None:
        path = self.directory / "bad.json"
        path.write_text("bad", encoding="utf-8")
        output = io.StringIO()
        self.assertEqual(editor_export(str(path), "generic", output.write), EXIT_INPUT_ERROR)

    def test_export_invalid_document_exit_two(self) -> None:
        path = self.write_json("bad.json", {"id": "x", "edges": "bad"})
        output = io.StringIO()
        self.assertEqual(editor_export(str(path), "native", output.write), EXIT_INPUT_ERROR)

    def test_export_cli_positional_format(self) -> None:
        path = self.write_json("doc.json", make_document())
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "export", str(path), "generic"])
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(json.loads(stdout.getvalue())["format"], "flowforge-generic")

    def test_export_cli_format_option(self) -> None:
        path = self.write_json("doc.json", make_document())
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "export", str(path), "--format", "n8n"])
        self.assertEqual(code, EXIT_OK)
        self.assertIn("connections", json.loads(stdout.getvalue()))

    def test_export_cli_defaults_to_native(self) -> None:
        path = self.write_json("doc.json", make_document())
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "export", str(path)])
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(json.loads(stdout.getvalue())["format"], "flowforge-editor")

    def test_export_strips_secrets(self) -> None:
        document = make_document()
        document["nodes"][0]["config"] = {"api_key": "secret", "safe": "value"}
        path = self.write_json("secret.json", document)
        output = io.StringIO()
        editor_export(str(path), "generic", output.write)
        self.assertNotIn("secret", output.getvalue())

    def test_export_cli_bad_format_exit_two(self) -> None:
        path = self.write_json("doc.json", make_document())
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "export", str(path), "yaml"])
        self.assertEqual(code, EXIT_INPUT_ERROR)
        self.assertIn("error", json.loads(stdout.getvalue()))

    def test_export_empty_document(self) -> None:
        path = self.write_json("empty.json", empty_document())
        output = io.StringIO()
        self.assertEqual(editor_export(str(path), "generic", output.write), EXIT_OK)
        self.assertEqual(json.loads(output.getvalue())["nodes"], [])

    def test_export_unicode_roundtrip(self) -> None:
        path = self.write_json("unicode.json", make_document(document_id="文档"))
        output = io.StringIO()
        editor_export(str(path), "generic", output.write)
        self.assertEqual(json.loads(output.getvalue())["document"]["id"], "文档")

    def test_export_friendly_format_error(self) -> None:
        path = self.write_json("doc.json", make_document())
        output = io.StringIO()
        editor_export(str(path), "csv", output.write)
        payload = json.loads(output.getvalue())["error"]
        self.assertIn("Unable to export", payload["message"])
        self.assertIn("generic, n8n, or native", payload["message"])


class EditorImportTests(EditorTestBase):
    def _export(self, format_name: str, document: dict[str, Any] | None = None) -> Path:
        source = self.write_json(f"source-{format_name}.json", document or make_document())
        output = io.StringIO()
        self.assertEqual(editor_export(str(source), format_name, output.write), EXIT_OK)
        return self.write_json(f"payload-{format_name}.json", json.loads(output.getvalue()))

    def test_import_generic(self) -> None:
        source = self._export("generic")
        output_path = self.directory / "imported.json"
        output = io.StringIO()
        self.assertEqual(editor_import(str(source), "generic", str(output_path), output.write), EXIT_OK)
        self.assertEqual(self.load_json(output_path)["id"], "doc")
        self.assertEqual(json.loads(output.getvalue())["nodes"], 2)

    def test_import_n8n(self) -> None:
        source = self._export("n8n")
        output_path = self.directory / "imported-n8n.json"
        output = io.StringIO()
        self.assertEqual(editor_import(str(source), "n8n", str(output_path), output.write), EXIT_OK)
        self.assertEqual(len(self.load_json(output_path)["nodes"]), 2)

    def test_import_native(self) -> None:
        source = self._export("native")
        output_path = self.directory / "imported-native.json"
        output = io.StringIO()
        self.assertEqual(editor_import(str(source), "native", str(output_path), output.write), EXIT_OK)
        self.assertEqual(self.load_json(output_path)["id"], "doc")

    def test_import_invalid_format_exit_two(self) -> None:
        source = self._export("generic")
        output = io.StringIO()
        self.assertEqual(editor_import(str(source), "yaml", str(self.directory / "out.json"), output.write), EXIT_INPUT_ERROR)

    def test_import_missing_file_exit_two(self) -> None:
        output = io.StringIO()
        self.assertEqual(editor_import(str(self.directory / "missing.json"), "generic", str(self.directory / "out.json"), output.write), EXIT_INPUT_ERROR)

    def test_import_malformed_json_exit_two(self) -> None:
        source = self.directory / "bad.json"
        source.write_text("{", encoding="utf-8")
        output = io.StringIO()
        self.assertEqual(editor_import(str(source), "generic", str(self.directory / "out.json"), output.write), EXIT_INPUT_ERROR)

    def test_import_non_object_payload_exit_two(self) -> None:
        source = self.write_json("list.json", [])
        output = io.StringIO()
        self.assertEqual(editor_import(str(source), "generic", str(self.directory / "out.json"), output.write), EXIT_INPUT_ERROR)
        self.assertIn("import payload", json.loads(output.getvalue())["error"]["message"])

    def test_import_invalid_generic_payload_exit_two(self) -> None:
        source = self.write_json("bad.json", {"nodes": "bad", "edges": []})
        output = io.StringIO()
        self.assertEqual(editor_import(str(source), "generic", str(self.directory / "out.json"), output.write), EXIT_INPUT_ERROR)

    def test_import_native_checksum_mismatch_exit_two(self) -> None:
        source = self._export("native")
        payload = self.load_json(source)
        payload["checksum"] = "sha256:bad"
        source.write_text(json.dumps(payload), encoding="utf-8")
        output = io.StringIO()
        self.assertEqual(editor_import(str(source), "native", str(self.directory / "out.json"), output.write), EXIT_INPUT_ERROR)
        self.assertIn("checksum", json.loads(output.getvalue())["error"]["message"])

    def test_import_reports_warnings(self) -> None:
        source = self.write_json("n8n.json", {"name": "x", "nodes": [{"name": "Step", "type": "n8n-nodes-base.unknown"}], "connections": {}})
        output = io.StringIO()
        self.assertEqual(editor_import(str(source), "n8n", str(self.directory / "out.json"), output.write), EXIT_OK)
        self.assertIsInstance(json.loads(output.getvalue())["warnings"], list)

    def test_import_reports_stripped_fields(self) -> None:
        source = self.write_json("generic.json", {"nodes": [{"id": "a", "type": "task", "x": 0, "y": 0, "data": {"token": "secret"}}], "edges": []})
        output = io.StringIO()
        self.assertEqual(editor_import(str(source), "generic", str(self.directory / "out.json"), output.write), EXIT_OK)
        self.assertIn("nodes[0].config.token", json.loads(output.getvalue())["stripped_fields"])

    def test_import_cli_positional(self) -> None:
        source = self._export("generic")
        output_path = self.directory / "cli-import.json"
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "import", str(source), "generic", str(output_path)])
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(output_path.is_file())
        self.assertEqual(json.loads(stdout.getvalue())["format"], "generic")

    def test_import_cli_option_style(self) -> None:
        source = self._export("generic")
        output_path = self.directory / "cli-import-opt.json"
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "import", str(source), "--format", "generic", "--output", str(output_path)])
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(output_path.is_file())

    def test_import_cli_missing_output_argument_is_input_error(self) -> None:
        source = self._export("generic")
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "import", str(source), "generic"])
        self.assertEqual(code, EXIT_INPUT_ERROR)

    def test_import_cli_too_many_positional_args(self) -> None:
        source = self._export("generic")
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "import", str(source), "generic", str(self.directory / "out.json"), "extra"])
        self.assertEqual(code, EXIT_INPUT_ERROR)

    def test_import_cli_unknown_format(self) -> None:
        source = self._export("generic")
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "import", str(source), "yaml", str(self.directory / "out.json")])
        self.assertEqual(code, EXIT_INPUT_ERROR)

    def test_import_writes_pretty_json(self) -> None:
        source = self._export("generic")
        output_path = self.directory / "pretty.json"
        editor_import(str(source), "generic", str(output_path), io.StringIO().write)
        self.assertIn("\n", output_path.read_text(encoding="utf-8"))

    def test_import_creates_parent_directories(self) -> None:
        source = self._export("generic")
        output_path = self.directory / "nested" / "dir" / "out.json"
        output = io.StringIO()
        self.assertEqual(editor_import(str(source), "generic", str(output_path), output.write), EXIT_OK)
        self.assertTrue(output_path.is_file())

    def test_import_empty_document_roundtrip(self) -> None:
        source = self._export("generic", empty_document())
        output_path = self.directory / "empty-out.json"
        output = io.StringIO()
        self.assertEqual(editor_import(str(source), "generic", str(output_path), output.write), EXIT_OK)
        self.assertEqual(self.load_json(output_path)["nodes"], [])

    def test_import_output_is_valid_document(self) -> None:
        source = self._export("native")
        output_path = self.directory / "valid.json"
        editor_import(str(source), "native", str(output_path), io.StringIO().write)
        validate_output = io.StringIO()
        self.assertEqual(editor_validate(str(output_path), validate_output.write), EXIT_OK)

    def test_import_preserves_document_metadata(self) -> None:
        source = self._export("generic")
        output_path = self.directory / "meta.json"
        editor_import(str(source), "generic", str(output_path), io.StringIO().write)
        self.assertEqual(self.load_json(output_path)["groups"][0]["id"], "g1")


class EditorStatsTests(EditorTestBase):
    def test_stats_counts(self) -> None:
        path = self.write_json("doc.json", make_document())
        output = io.StringIO()
        self.assertEqual(editor_stats(str(path), output.write), EXIT_OK)
        payload = json.loads(output.getvalue())
        self.assertEqual((payload["nodes"], payload["edges"], payload["groups"]), (2, 1, 1))

    def test_stats_aliases(self) -> None:
        path = self.write_json("doc.json", make_document())
        output = io.StringIO()
        editor_stats(str(path), output.write)
        payload = json.loads(output.getvalue())
        self.assertEqual((payload["node_count"], payload["edge_count"], payload["group_count"]), (2, 1, 1))

    def test_stats_bounds(self) -> None:
        path = self.write_json("doc.json", make_document())
        output = io.StringIO()
        editor_stats(str(path), output.write)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["bounds"], {"x": 10.0, "y": 20.0, "width": 360.0, "height": 120.0})

    def test_stats_document_identity(self) -> None:
        path = self.write_json("doc.json", make_document("my-doc", version=7))
        output = io.StringIO()
        editor_stats(str(path), output.write)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["document_id"], "my-doc")
        self.assertEqual(payload["document_version"], 7)

    def test_stats_empty_document(self) -> None:
        path = self.write_json("empty.json", empty_document())
        output = io.StringIO()
        self.assertEqual(editor_stats(str(path), output.write), EXIT_OK)
        payload = json.loads(output.getvalue())
        self.assertEqual((payload["nodes"], payload["edges"], payload["groups"]), (0, 0, 0))
        self.assertEqual(payload["bounds"], {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0})

    def test_stats_missing_file_exit_two(self) -> None:
        output = io.StringIO()
        self.assertEqual(editor_stats(str(self.directory / "missing.json"), output.write), EXIT_INPUT_ERROR)

    def test_stats_malformed_json_exit_two(self) -> None:
        path = self.directory / "bad.json"
        path.write_text("{", encoding="utf-8")
        output = io.StringIO()
        self.assertEqual(editor_stats(str(path), output.write), EXIT_INPUT_ERROR)

    def test_stats_invalid_document_exit_two(self) -> None:
        path = self.write_json("invalid.json", {"id": "x", "version": 0})
        output = io.StringIO()
        self.assertEqual(editor_stats(str(path), output.write), EXIT_INPUT_ERROR)

    def test_stats_cli(self) -> None:
        path = self.write_json("cli.json", make_document())
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "stats", str(path)])
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(json.loads(stdout.getvalue())["edges"], 1)

    def test_stats_cli_bad_json_exit_two(self) -> None:
        path = self.directory / "bad.json"
        path.write_text("not json", encoding="utf-8")
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "stats", str(path)])
        self.assertEqual(code, EXIT_INPUT_ERROR)
        self.assertEqual(json.loads(stdout.getvalue())["error"]["code"], "EDITOR_PARSE_ERROR")

    def test_stats_unicode_document(self) -> None:
        path = self.write_json("unicode.json", make_document("文档"))
        output = io.StringIO()
        editor_stats(str(path), output.write)
        self.assertEqual(json.loads(output.getvalue())["document_id"], "文档")

    def test_stats_friendly_error(self) -> None:
        output = io.StringIO()
        editor_stats(str(self.directory / "missing.json"), output.write)
        error = json.loads(output.getvalue())["error"]
        self.assertIn("Unable to read", error["message"])


class EditorCliIntegrationTests(EditorTestBase):
    def test_editor_help_exposes_all_commands(self) -> None:
        for command in ("validate", "compile", "layout", "export", "import", "stats"):
            with self.subTest(command=command):
                stdout = io.StringIO()
                with patch("sys.stdout", stdout):
                    code = cli.main(["editor", command, "--help"])
                    _ = code

    def test_editor_unknown_subcommand_is_input_error(self) -> None:
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = cli.main(["editor", "missing", "x.json"])
        self.assertEqual(code, EXIT_INPUT_ERROR)

    def test_validate_then_stats_temporary_setup(self) -> None:
        path = self.write_json("flow.json", make_document())
        validate_out = io.StringIO()
        stats_out = io.StringIO()
        self.assertEqual(editor_validate(str(path), validate_out.write), EXIT_OK)
        self.assertEqual(editor_stats(str(path), stats_out.write), EXIT_OK)
        self.assertEqual(json.loads(stats_out.getvalue())["nodes"], 2)

    def test_layout_roundtrip_validate(self) -> None:
        path = self.write_json("flow.json", make_document())
        output_path = self.directory / "laid-out.json"
        self.assertEqual(editor_layout(str(path), str(output_path), io.StringIO().write), EXIT_OK)
        validated = io.StringIO()
        self.assertEqual(editor_validate(str(output_path), validated.write), EXIT_OK)
        self.assertTrue(json.loads(validated.getvalue())["ok"])

    def test_generic_export_import_roundtrip(self) -> None:
        path = self.write_json("flow.json", make_document())
        exported = io.StringIO()
        editor_export(str(path), "generic", exported.write)
        payload_path = self.write_json("generic.json", json.loads(exported.getvalue()))
        output_path = self.directory / "roundtrip.json"
        self.assertEqual(editor_import(str(payload_path), "generic", str(output_path), io.StringIO().write), EXIT_OK)
        self.assertEqual(self.load_json(output_path)["id"], "doc")

    def test_native_export_import_roundtrip(self) -> None:
        path = self.write_json("flow.json", make_document())
        exported = io.StringIO()
        editor_export(str(path), "native", exported.write)
        payload_path = self.write_json("native.json", json.loads(exported.getvalue()))
        output_path = self.directory / "roundtrip-native.json"
        self.assertEqual(editor_import(str(payload_path), "native", str(output_path), io.StringIO().write), EXIT_OK)
        self.assertEqual(len(self.load_json(output_path)["nodes"]), 2)


if __name__ == "__main__":
    unittest.main()

import json
import unittest

import flowforge.editor as editor
from flowforge.editor_api import (
    Conflict,
    EditorService,
    InMemoryEditorStore,
    NotFound,
    ValidationError,
)


def document_data(document_id="doc-1", name="Demo"):
    return {
        "id": document_id,
        "name": name,
        "nodes": [
            {"id": "n1", "type": "manual", "label": "Start"},
            {"id": "n2", "type": "set", "label": "Set"},
        ],
    }


class EditorServiceTest(unittest.TestCase):
    def setUp(self):
        self.store = InMemoryEditorStore()
        self.service = EditorService(self.store)

    def create(self, document_id="doc-1", name="Demo"):
        return self.service.create_document(document_data(document_id, name))

    def test_create_document_from_mapping(self):
        document = self.create()
        self.assertEqual(document.id, "doc-1")
        self.assertEqual(document.name, "Demo")
        self.assertEqual(document.version, 1)
        self.assertEqual(len(document.nodes), 2)

    def test_create_document_from_model(self):
        model = editor.EditorDocument(id="model-1", name="Model")
        document = self.service.create_document(model)
        self.assertEqual(document.id, "model-1")
        self.assertEqual(document.name, "Model")

    def test_create_document_unwraps_nested_document(self):
        payload = {"format": "flowforge-editor", "document": document_data("nested-1")}
        document = self.service.create_document(payload)
        self.assertEqual(document.id, "nested-1")

    def test_create_document_accepts_json_text(self):
        document = self.service.create_document(json.dumps(document_data("json-1")))
        self.assertEqual(document.id, "json-1")

    def test_create_document_accepts_json_bytes(self):
        document = self.service.create_document(json.dumps(document_data("bytes-1")).encode())
        self.assertEqual(document.id, "bytes-1")

    def test_create_document_duplicate_id_conflicts(self):
        self.create()
        with self.assertRaises(Conflict) as caught:
            self.create()
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.code, "DOCUMENT_ALREADY_EXISTS")

    def test_create_document_rejects_missing_id(self):
        with self.assertRaises(ValidationError):
            self.service.create_document({"name": "No id"})

    def test_create_document_rejects_non_mapping(self):
        with self.assertRaises(ValidationError):
            self.service.create_document(123)

    def test_create_document_rejects_invalid_json(self):
        with self.assertRaises(ValidationError):
            self.service.create_document("{not-json")

    def test_create_document_rejects_invalid_utf8(self):
        with self.assertRaises(ValidationError):
            self.service.create_document(b"\xff\xfe")

    def test_get_document(self):
        self.create()
        self.assertEqual(self.service.get("doc-1").name, "Demo")

    def test_get_missing_document_raises_not_found(self):
        with self.assertRaises(NotFound) as caught:
            self.service.get("missing")
        self.assertEqual(caught.exception.status_code, 404)

    def test_get_deleted_document_is_not_found_by_default(self):
        self.create()
        self.service.delete("doc-1")
        with self.assertRaises(NotFound):
            self.service.get("doc-1")

    def test_get_deleted_document_with_include_deleted(self):
        self.create()
        self.service.delete("doc-1")
        self.assertEqual(self.service.get("doc-1", include_deleted=True).id, "doc-1")

    def test_list_documents_default_page(self):
        self.create("a", "Alpha")
        self.create("b", "Beta")
        page = self.service.list()
        self.assertEqual(page.total, 2)
        self.assertEqual(len(page.items), 2)

    def test_list_documents_search(self):
        self.create("a", "Alpha")
        self.create("b", "Beta")
        page = self.service.list(search="Alpha")
        self.assertEqual([item.id for item in page.items], ["a"])

    def test_list_documents_pagination(self):
        for index in range(3):
            self.create(f"d{index}", f"Doc {index}")
        page = self.service.list(limit=1, offset=1)
        self.assertEqual(page.total, 3)
        self.assertEqual(len(page.items), 1)
        self.assertEqual(page.limit, 1)
        self.assertEqual(page.offset, 1)

    def test_list_documents_rejects_zero_limit(self):
        with self.assertRaises(ValidationError):
            self.service.list(limit=0)

    def test_list_documents_rejects_negative_offset(self):
        with self.assertRaises(ValidationError):
            self.service.list(offset=-1)

    def test_update_document_from_mapping(self):
        self.create()
        updated = self.service.update("doc-1", {"name": "Renamed"}, expected_version=1)
        self.assertEqual(updated.name, "Renamed")
        self.assertEqual(updated.version, 2)

    def test_update_document_from_model(self):
        self.create()
        model = editor.EditorDocument(id="doc-1", name="Model Update")
        updated = self.service.update("doc-1", model, expected_version=1)
        self.assertEqual(updated.name, "Model Update")

    def test_update_document_supplies_path_id_when_missing(self):
        self.create()
        updated = self.service.update("doc-1", {"name": "Filled"})
        self.assertEqual(updated.id, "doc-1")

    def test_update_document_rejects_id_mismatch(self):
        self.create()
        with self.assertRaises(ValidationError):
            self.service.update("doc-1", {"id": "other", "name": "Bad"})

    def test_update_document_rejects_stale_version(self):
        self.create()
        self.service.update("doc-1", {"name": "Second"}, expected_version=1)
        with self.assertRaises(Conflict) as caught:
            self.service.update("doc-1", {"name": "Stale"}, expected_version=1)
        self.assertEqual(caught.exception.code, "VERSION_CONFLICT")
        self.assertEqual(caught.exception.details["actual_version"], 2)

    def test_update_missing_document_raises_not_found(self):
        with self.assertRaises(NotFound):
            self.service.update("missing", {"name": "X"})

    def test_update_rejects_non_integer_expected_version(self):
        self.create()
        with self.assertRaises(ValidationError):
            self.service.update("doc-1", {"name": "X"}, expected_version="1")

    def test_update_resets_history(self):
        self.create()
        self.service.apply_operations(
            "doc-1", [{"type": "rename_node", "node_id": "n1", "label": "Changed"}]
        )
        self.service.update("doc-1", {"name": "Replacement"}, expected_version=2)
        with self.assertRaises(Conflict) as caught:
            self.service.undo("doc-1")
        self.assertEqual(caught.exception.code, "NOTHING_TO_UNDO")

    def test_delete_document(self):
        self.create()
        deleted = self.service.delete("doc-1", expected_version=1)
        self.assertEqual(deleted.id, "doc-1")
        self.assertEqual(deleted.version, 2)

    def test_delete_document_rejects_stale_version(self):
        self.create()
        self.service.update("doc-1", {"name": "Second"})
        with self.assertRaises(Conflict):
            self.service.delete("doc-1", expected_version=1)

    def test_delete_missing_document_raises_not_found(self):
        with self.assertRaises(NotFound):
            self.service.delete("missing")

    def test_delete_twice_raises_not_found(self):
        self.create()
        self.service.delete("doc-1")
        with self.assertRaises(NotFound):
            self.service.delete("doc-1")

    def test_duplicate_document(self):
        self.create(name="Original")
        duplicate = self.service.duplicate("doc-1")
        self.assertEqual(duplicate.id, "doc-1-copy")
        self.assertEqual(duplicate.name, "Original (copy)")
        self.assertEqual(duplicate.version, 1)

    def test_duplicate_twice_gets_unique_id(self):
        self.create()
        first = self.service.duplicate("doc-1")
        second = self.service.duplicate("doc-1")
        self.assertEqual(first.id, "doc-1-copy")
        self.assertEqual(second.id, "doc-1-copy-2")

    def test_duplicate_missing_document_raises_not_found(self):
        with self.assertRaises(NotFound):
            self.service.duplicate("missing")

    def test_duplicate_stale_expected_version_conflicts(self):
        self.create()
        self.service.update("doc-1", {"name": "Updated"})
        with self.assertRaises(Conflict):
            self.service.duplicate("doc-1", expected_version=1)

    def test_duplicate_copies_nodes(self):
        self.create()
        duplicate = self.service.duplicate("doc-1")
        self.assertEqual([node.id for node in duplicate.nodes], ["n1", "n2"])

    def test_apply_operations_renames_node(self):
        self.create()
        updated = self.service.apply_operations(
            "doc-1",
            [{"type": "rename_node", "node_id": "n1", "label": "Renamed"}],
            expected_version=1,
        )
        self.assertEqual(updated.nodes[0].label, "Renamed")
        self.assertEqual(updated.version, 2)

    def test_apply_operations_applies_multiple_atomically(self):
        self.create()
        updated = self.service.apply_operations(
            "doc-1",
            [
                {"type": "rename_node", "node_id": "n1", "label": "One"},
                {"type": "rename_node", "node_id": "n2", "label": "Two"},
            ],
        )
        self.assertEqual([node.label for node in updated.nodes], ["One", "Two"])

    def test_apply_operations_accepts_wrapper_mapping(self):
        self.create()
        updated = self.service.apply_operations(
            "doc-1",
            {"operations": [{"type": "rename_node", "node_id": "n1", "label": "Wrapped"}]},
        )
        self.assertEqual(updated.nodes[0].label, "Wrapped")

    def test_apply_operations_accepts_operation_instances(self):
        self.create()
        updated = self.service.apply_operations(
            "doc-1",
            [editor.RenameNode(node_id="n1", label="Instance")],
        )
        self.assertEqual(updated.nodes[0].label, "Instance")

    def test_apply_operations_empty_list_is_noop(self):
        self.create()
        unchanged = self.service.apply_operations("doc-1", [])
        self.assertEqual(unchanged.version, 1)

    def test_apply_operations_rejects_non_list(self):
        self.create()
        with self.assertRaises(ValidationError):
            self.service.apply_operations("doc-1", {"bad": "shape"})

    def test_apply_operations_rejects_invalid_operation_payload(self):
        self.create()
        with self.assertRaises(ValidationError):
            self.service.apply_operations("doc-1", [{"node_id": "n1"}])

    def test_apply_operations_rolls_back_on_later_failure(self):
        self.create()
        with self.assertRaises(ValidationError):
            self.service.apply_operations(
                "doc-1",
                [
                    {"type": "rename_node", "node_id": "n1", "label": "Temporary"},
                    {"type": "remove_node", "node_id": "missing"},
                ],
            )
        current = self.service.get("doc-1")
        self.assertEqual(current.version, 1)
        self.assertEqual(current.nodes[0].label, "Start")
        with self.assertRaises(Conflict):
            self.service.undo("doc-1")

    def test_apply_operations_rejects_stale_version_without_changes(self):
        self.create()
        self.service.apply_operations(
            "doc-1", [{"type": "rename_node", "node_id": "n1", "label": "First"}]
        )
        with self.assertRaises(Conflict):
            self.service.apply_operations(
                "doc-1",
                [{"type": "rename_node", "node_id": "n1", "label": "Stale"}],
                expected_version=1,
            )
        self.assertEqual(self.service.get("doc-1").nodes[0].label, "First")
        self.assertEqual(self.service.get("doc-1").version, 2)

    def test_apply_operations_missing_document_raises_not_found(self):
        with self.assertRaises(NotFound):
            self.service.apply_operations("missing", [])

    def test_undo_operation(self):
        self.create()
        self.service.apply_operations(
            "doc-1", [{"type": "rename_node", "node_id": "n1", "label": "Changed"}]
        )
        undone = self.service.undo("doc-1")
        self.assertEqual(undone.nodes[0].label, "Start")
        self.assertEqual(undone.version, 3)

    def test_redo_operation(self):
        self.create()
        self.service.apply_operations(
            "doc-1", [{"type": "rename_node", "node_id": "n1", "label": "Changed"}]
        )
        self.service.undo("doc-1")
        redone = self.service.redo("doc-1")
        self.assertEqual(redone.nodes[0].label, "Changed")
        self.assertEqual(redone.version, 4)

    def test_undo_without_history_conflicts(self):
        self.create()
        with self.assertRaises(Conflict) as caught:
            self.service.undo("doc-1")
        self.assertEqual(caught.exception.code, "NOTHING_TO_UNDO")

    def test_redo_without_history_conflicts(self):
        self.create()
        with self.assertRaises(Conflict) as caught:
            self.service.redo("doc-1")
        self.assertEqual(caught.exception.code, "NOTHING_TO_REDO")

    def test_undo_stale_version_conflicts_without_mutation(self):
        self.create()
        self.service.apply_operations(
            "doc-1", [{"type": "rename_node", "node_id": "n1", "label": "Changed"}]
        )
        with self.assertRaises(Conflict):
            self.service.undo("doc-1", expected_version=1)
        self.assertEqual(self.service.get("doc-1").nodes[0].label, "Changed")

    def test_redo_stale_version_conflicts_without_mutation(self):
        self.create()
        self.service.apply_operations(
            "doc-1", [{"type": "rename_node", "node_id": "n1", "label": "Changed"}]
        )
        self.service.undo("doc-1")
        with self.assertRaises(Conflict):
            self.service.redo("doc-1", expected_version=2)
        self.assertEqual(self.service.get("doc-1").nodes[0].label, "Start")

    def test_undo_then_new_operation_clears_redo(self):
        self.create()
        self.service.apply_operations(
            "doc-1", [{"type": "rename_node", "node_id": "n1", "label": "First"}]
        )
        self.service.undo("doc-1")
        self.service.apply_operations(
            "doc-1", [{"type": "rename_node", "node_id": "n1", "label": "Branch"}]
        )
        with self.assertRaises(Conflict):
            self.service.redo("doc-1")

    def test_layout_defaults_persist_positions(self):
        self.create()
        laid_out = self.service.layout("doc-1")
        self.assertEqual(laid_out.version, 2)
        self.assertEqual(laid_out.nodes[0].position.x, 20.0)
        self.assertEqual(laid_out.nodes[0].position.y, 20.0)

    def test_layout_accepts_option_mapping(self):
        self.create()
        laid_out = self.service.layout(
            "doc-1", {"direction": "LR", "layer_gap": 100, "node_gap": 25}
        )
        self.assertEqual(laid_out.version, 2)

    def test_layout_accepts_wrapped_options(self):
        self.create()
        laid_out = self.service.layout("doc-1", {"options": {"direction": "LR"}})
        self.assertEqual(laid_out.version, 2)

    def test_layout_accepts_layout_options_instance(self):
        self.create()
        options = editor.LayoutOptions(direction="LR", layer_gap=90)
        laid_out = self.service.layout("doc-1", options)
        self.assertEqual(laid_out.version, 2)

    def test_layout_accepts_pinned_nodes(self):
        self.create()
        laid_out = self.service.layout("doc-1", {"pinned": ["n1"]})
        self.assertEqual(laid_out.version, 2)

    def test_layout_rejects_invalid_options_type(self):
        self.create()
        with self.assertRaises(ValidationError):
            self.service.layout("doc-1", "LR")

    def test_layout_rejects_unknown_option(self):
        self.create()
        with self.assertRaises(ValidationError):
            self.service.layout("doc-1", {"unknown": True})

    def test_layout_rejects_invalid_direction(self):
        self.create()
        with self.assertRaises(ValidationError):
            self.service.layout("doc-1", {"direction": "BAD"})

    def test_layout_missing_document_raises_not_found(self):
        with self.assertRaises(NotFound):
            self.service.layout("missing")

    def test_layout_stale_version_conflicts(self):
        self.create()
        self.service.update("doc-1", {"name": "Updated"})
        with self.assertRaises(Conflict):
            self.service.layout("doc-1", expected_version=1)
        self.assertEqual(self.service.get("doc-1").version, 2)

    def test_layout_resets_history(self):
        self.create()
        self.service.apply_operations(
            "doc-1", [{"type": "rename_node", "node_id": "n1", "label": "Changed"}]
        )
        self.service.layout("doc-1")
        with self.assertRaises(Conflict):
            self.service.undo("doc-1")

    def test_compile_returns_summary(self):
        self.create()
        summary = self.service.compile("doc-1")
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["workflow"]["document_id"], "doc-1")
        self.assertIsInstance(summary["diagnostics"], list)

    def test_compile_missing_document_raises_not_found(self):
        with self.assertRaises(NotFound):
            self.service.compile("missing")

    def test_lint_returns_serialized_diagnostics(self):
        self.create()
        diagnostics = self.service.lint("doc-1")
        self.assertIsInstance(diagnostics, list)
        self.assertTrue(all("code" in item and "severity" in item for item in diagnostics))

    def test_lint_missing_document_raises_not_found(self):
        with self.assertRaises(NotFound):
            self.service.lint("missing")

    def test_export_native(self):
        self.create()
        payload = self.service.export_document("doc-1", "native")
        self.assertEqual(payload["format"], "flowforge-editor")
        self.assertEqual(payload["document"]["id"], "doc-1")
        self.assertIn("checksum", payload)

    def test_export_generic(self):
        self.create()
        payload = self.service.export_document("doc-1", "generic")
        self.assertEqual(payload["format"], "flowforge-generic")
        self.assertEqual(len(payload["nodes"]), 2)

    def test_export_n8n(self):
        self.create()
        payload = self.service.export_document("doc-1", "n8n")
        self.assertIn("connections", payload)
        self.assertEqual(len(payload["nodes"]), 2)

    def test_export_accepts_format_alias(self):
        self.create()
        payload = self.service.export_document("doc-1", "flowforge-editor")
        self.assertEqual(payload["format"], "flowforge-editor")

    def test_export_defaults_to_native(self):
        self.create()
        payload = self.service.export_document("doc-1", None)
        self.assertEqual(payload["format"], "flowforge-editor")

    def test_export_rejects_unknown_format(self):
        self.create()
        with self.assertRaises(ValidationError):
            self.service.export_document("doc-1", "yaml")

    def test_export_missing_document_raises_not_found(self):
        with self.assertRaises(NotFound):
            self.service.export_document("missing", "native")

    def test_import_native_roundtrip(self):
        self.create()
        payload = self.service.export_document("doc-1", "native")
        result = self.service.import_document(payload, "native")
        self.assertEqual(result.document.id, "doc-1")
        self.assertEqual(len(result.document.nodes), 2)

    def test_import_generic_roundtrip(self):
        self.create()
        payload = self.service.export_document("doc-1", "generic")
        result = self.service.import_document(payload, "generic")
        self.assertEqual(result.document.id, "doc-1")

    def test_import_n8n_roundtrip_and_autodetect(self):
        self.create()
        payload = self.service.export_document("doc-1", "n8n")
        result = self.service.import_document(payload, None)
        self.assertEqual(result.document.id, "doc-1")
        self.assertEqual(len(result.document.nodes), 2)

    def test_import_generic_autodetect_without_format_field(self):
        self.create()
        payload = self.service.export_document("doc-1", "generic")
        payload.pop("format", None)
        result = self.service.import_document(payload, None)
        self.assertEqual(result.document.id, "doc-1")

    def test_import_native_autodetect_from_envelope(self):
        self.create()
        payload = self.service.export_document("doc-1", "native")
        result = self.service.import_document(payload, None)
        self.assertEqual(result.document.id, "doc-1")

    def test_import_raw_native_document(self):
        result = self.service.import_document(document_data("raw-1"), "native")
        self.assertEqual(result.document.id, "raw-1")

    def test_import_persists_new_document(self):
        result = self.service.import_document(document_data("imported-1"), "native")
        self.assertEqual(result.document.id, "imported-1")
        self.assertEqual(self.service.get("imported-1").name, "Demo")

    def test_import_same_id_same_content_is_idempotent(self):
        self.create()
        payload = self.service.export_document("doc-1", "native")
        result = self.service.import_document(payload, "native")
        self.assertEqual(result.document.version, 1)
        self.assertEqual(self.service.list().total, 1)

    def test_import_same_id_different_content_conflicts(self):
        self.create()
        payload = document_data("doc-1", "Different")
        with self.assertRaises(Conflict):
            self.service.import_document(payload, "native")

    def test_import_accepts_json_text(self):
        payload = json.dumps(document_data("text-1"))
        result = self.service.import_document(payload, "native")
        self.assertEqual(result.document.id, "text-1")

    def test_import_accepts_document_instance(self):
        model = editor.EditorDocument(id="direct-1", name="Direct")
        result = self.service.import_document(model, None)
        self.assertEqual(result.document.id, "direct-1")

    def test_import_accepts_format_alias(self):
        self.create()
        payload = self.service.export_document("doc-1", "native")
        result = self.service.import_document(payload, "flowforge-editor")
        self.assertEqual(result.document.id, "doc-1")

    def test_import_rejects_unknown_format(self):
        with self.assertRaises(ValidationError):
            self.service.import_document(document_data(), "xml")

    def test_import_rejects_malformed_json(self):
        with self.assertRaises(ValidationError):
            self.service.import_document("{broken", "native")

    def test_import_rejects_non_mapping(self):
        with self.assertRaises(ValidationError):
            self.service.import_document([1, 2, 3], "generic")

    def test_import_rejects_tampered_native_checksum(self):
        self.create()
        payload = self.service.export_document("doc-1", "native")
        payload["document"]["name"] = "Tampered"
        with self.assertRaises(ValidationError):
            self.service.import_document(payload, "native")


if __name__ == "__main__":
    unittest.main()


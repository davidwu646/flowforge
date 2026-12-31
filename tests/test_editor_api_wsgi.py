import io
import json
import unittest

from flowforge.editor_api import EditorService, InMemoryEditorStore, make_editor_app


def document_data(document_id="doc-1", name="Demo"):
    return {
        "id": document_id,
        "name": name,
        "nodes": [
            {"id": "n1", "type": "manual", "label": "Start"},
            {"id": "n2", "type": "set", "label": "Set"},
        ],
    }


class EditorApiWsgiTest(unittest.TestCase):
    def setUp(self):
        self.store = InMemoryEditorStore()
        self.service = EditorService(self.store)
        self.app = make_editor_app(self.service)

    def create(self, document_id="doc-1", name="Demo"):
        return self.service.create_document(document_data(document_id, name))

    def call(
        self,
        method,
        path,
        *,
        body=None,
        raw_body=None,
        query="",
        if_match=None,
        content_length="auto",
    ):
        if raw_body is not None:
            payload = raw_body if isinstance(raw_body, bytes) else raw_body.encode("utf-8")
        elif body is not None:
            payload = json.dumps(body).encode("utf-8")
        else:
            payload = b""
        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "CONTENT_TYPE": "application/json",
            "CONTENT_LENGTH": str(len(payload)) if content_length == "auto" else content_length,
            "wsgi.input": io.BytesIO(payload),
            "wsgi.url_scheme": "http",
            "SERVER_NAME": "test",
            "SERVER_PORT": "80",
        }
        if if_match is not None:
            environ["HTTP_IF_MATCH"] = str(if_match)
        captured = {}

        def start_response(status, headers, exc_info=None):
            captured["status"] = status
            captured["headers"] = dict(headers)
            captured["header_list"] = headers

        chunks = self.app(environ, start_response)
        raw_response = b"".join(chunks)
        return {
            "status": int(captured["status"].split(" ", 1)[0]),
            "headers": captured["headers"],
            "header_list": captured["header_list"],
            "raw": raw_response,
            "json": json.loads(raw_response.decode("utf-8")),
        }

    def test_post_documents_creates_document(self):
        response = self.call("POST", "/editor/documents", body=document_data())
        self.assertEqual(response["status"], 201)
        self.assertEqual(response["json"]["id"], "doc-1")
        self.assertEqual(response["headers"]["ETag"], "1")
        self.assertEqual(response["headers"]["Content-Type"], "application/json; charset=utf-8")

    def test_post_documents_includes_content_length(self):
        response = self.call("POST", "/editor/documents", body=document_data())
        self.assertEqual(int(response["headers"]["Content-Length"]), len(response["raw"]))

    def test_post_documents_invalid_json_is_400(self):
        response = self.call("POST", "/editor/documents", raw_body=b"{")
        self.assertEqual(response["status"], 400)
        self.assertEqual(response["json"]["error"]["code"], "BAD_REQUEST")

    def test_post_documents_empty_body_is_400(self):
        response = self.call("POST", "/editor/documents")
        self.assertEqual(response["status"], 400)

    def test_post_documents_invalid_document_is_422(self):
        response = self.call("POST", "/editor/documents", body={"name": "No id"})
        self.assertEqual(response["status"], 422)
        self.assertIn("code", response["json"]["error"])

    def test_post_documents_non_object_body_is_422(self):
        response = self.call("POST", "/editor/documents", body=[1, 2])
        self.assertEqual(response["status"], 422)

    def test_post_documents_duplicate_is_409(self):
        self.create()
        response = self.call("POST", "/editor/documents", body=document_data())
        self.assertEqual(response["status"], 409)
        self.assertEqual(response["json"]["error"]["code"], "DOCUMENT_ALREADY_EXISTS")

    def test_get_document_returns_json_and_etag(self):
        self.create()
        response = self.call("GET", "/editor/documents/doc-1")
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["name"], "Demo")
        self.assertEqual(response["headers"]["ETag"], "1")

    def test_get_missing_document_is_404(self):
        response = self.call("GET", "/editor/documents/missing")
        self.assertEqual(response["status"], 404)
        self.assertEqual(response["json"]["error"]["code"], "EDITOR_DOCUMENT_NOT_FOUND")
        self.assertIn("message", response["json"]["error"])

    def test_get_document_decodes_path_id(self):
        self.create("space id", "Spaced")
        response = self.call("GET", "/editor/documents/space%20id")
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["id"], "space id")

    def test_list_documents_default_page(self):
        self.create("a", "Alpha")
        self.create("b", "Beta")
        response = self.call("GET", "/editor/documents")
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["total"], 2)
        self.assertEqual(len(response["json"]["items"]), 2)

    def test_list_documents_search(self):
        self.create("a", "Alpha")
        self.create("b", "Beta")
        response = self.call("GET", "/editor/documents", query="search=Alpha")
        self.assertEqual([item["id"] for item in response["json"]["items"]], ["a"])

    def test_list_documents_pagination(self):
        for index in range(3):
            self.create(f"d{index}", f"Doc {index}")
        response = self.call("GET", "/editor/documents", query="limit=1&offset=1")
        self.assertEqual(response["status"], 200)
        self.assertEqual(len(response["json"]["items"]), 1)
        self.assertEqual(response["json"]["total"], 3)
        self.assertTrue(response["json"]["has_more"])

    def test_list_documents_bad_limit_syntax_is_400(self):
        response = self.call("GET", "/editor/documents", query="limit=abc")
        self.assertEqual(response["status"], 400)

    def test_list_documents_zero_limit_is_422(self):
        response = self.call("GET", "/editor/documents", query="limit=0")
        self.assertEqual(response["status"], 422)

    def test_list_documents_negative_offset_is_422(self):
        response = self.call("GET", "/editor/documents", query="offset=-1")
        self.assertEqual(response["status"], 422)

    def test_put_document_with_matching_if_match(self):
        self.create()
        response = self.call(
            "PUT",
            "/editor/documents/doc-1",
            body={"id": "doc-1", "name": "Updated"},
            if_match="1",
        )
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["name"], "Updated")
        self.assertEqual(response["headers"]["ETag"], "2")

    def test_put_document_without_if_match(self):
        self.create()
        response = self.call(
            "PUT", "/editor/documents/doc-1", body={"id": "doc-1", "name": "Free"}
        )
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["version"], 2)

    def test_put_document_accepts_quoted_if_match(self):
        self.create()
        response = self.call(
            "PUT",
            "/editor/documents/doc-1",
            body={"id": "doc-1", "name": "Quoted"},
            if_match='"1"',
        )
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["name"], "Quoted")

    def test_put_document_accepts_star_if_match(self):
        self.create()
        response = self.call(
            "PUT",
            "/editor/documents/doc-1",
            body={"id": "doc-1", "name": "Star"},
            if_match="*",
        )
        self.assertEqual(response["status"], 200)

    def test_put_document_stale_if_match_is_409(self):
        self.create()
        response = self.call(
            "PUT",
            "/editor/documents/doc-1",
            body={"id": "doc-1", "name": "Stale"},
            if_match="2",
        )
        self.assertEqual(response["status"], 409)
        self.assertEqual(response["json"]["error"]["code"], "VERSION_CONFLICT")
        self.assertEqual(response["json"]["error"]["details"]["actual_version"], 1)

    def test_put_document_invalid_if_match_is_400(self):
        self.create()
        response = self.call(
            "PUT",
            "/editor/documents/doc-1",
            body={"id": "doc-1", "name": "Bad"},
            if_match="abc",
        )
        self.assertEqual(response["status"], 400)

    def test_put_document_id_mismatch_is_422(self):
        self.create()
        response = self.call(
            "PUT", "/editor/documents/doc-1", body={"id": "other", "name": "Bad"}
        )
        self.assertEqual(response["status"], 422)

    def test_put_document_invalid_json_is_400(self):
        self.create()
        response = self.call("PUT", "/editor/documents/doc-1", raw_body=b"nope")
        self.assertEqual(response["status"], 400)

    def test_put_missing_document_is_404(self):
        response = self.call("PUT", "/editor/documents/missing", body={"name": "X"})
        self.assertEqual(response["status"], 404)

    def test_put_document_invalid_payload_is_422(self):
        self.create()
        response = self.call(
            "PUT",
            "/editor/documents/doc-1",
            body={"id": "doc-1", "nodes": [{"id": "n1"}]},
        )
        self.assertEqual(response["status"], 422)

    def test_delete_document_with_matching_if_match(self):
        self.create()
        response = self.call("DELETE", "/editor/documents/doc-1", if_match="1")
        self.assertEqual(response["status"], 200)
        self.assertTrue(response["json"]["deleted"])
        self.assertEqual(response["headers"]["ETag"], "2")

    def test_delete_document_without_if_match(self):
        self.create()
        response = self.call("DELETE", "/editor/documents/doc-1")
        self.assertEqual(response["status"], 200)
        self.assertTrue(response["json"]["deleted"])

    def test_delete_document_stale_if_match_is_409(self):
        self.create()
        response = self.call("DELETE", "/editor/documents/doc-1", if_match="2")
        self.assertEqual(response["status"], 409)

    def test_delete_missing_document_is_404(self):
        response = self.call("DELETE", "/editor/documents/missing")
        self.assertEqual(response["status"], 404)

    def test_operations_rename_node(self):
        self.create()
        response = self.call(
            "POST",
            "/editor/documents/doc-1/operations",
            body=[{"type": "rename_node", "node_id": "n1", "label": "Updated"}],
            if_match="1",
        )
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["nodes"][0]["label"], "Updated")
        self.assertEqual(response["headers"]["ETag"], "2")

    def test_operations_accepts_wrapped_list(self):
        self.create()
        response = self.call(
            "POST",
            "/editor/documents/doc-1/operations",
            body={"operations": [{"type": "rename_node", "node_id": "n1", "label": "Wrap"}]},
        )
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["nodes"][0]["label"], "Wrap")

    def test_operations_empty_list_is_noop(self):
        self.create()
        response = self.call("POST", "/editor/documents/doc-1/operations", body=[])
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["version"], 1)

    def test_operations_stale_if_match_is_409(self):
        self.create()
        response = self.call(
            "POST",
            "/editor/documents/doc-1/operations",
            body=[{"type": "rename_node", "node_id": "n1", "label": "Stale"}],
            if_match="9",
        )
        self.assertEqual(response["status"], 409)
        self.assertEqual(response["json"]["error"]["code"], "VERSION_CONFLICT")

    def test_operations_invalid_operation_is_422(self):
        self.create()
        response = self.call(
            "POST",
            "/editor/documents/doc-1/operations",
            body=[{"type": "rename_node", "node_id": "missing", "label": "X"}],
        )
        self.assertEqual(response["status"], 422)

    def test_operations_invalid_shape_is_422(self):
        self.create()
        response = self.call(
            "POST", "/editor/documents/doc-1/operations", body={"bad": []}
        )
        self.assertEqual(response["status"], 422)

    def test_operations_empty_body_is_400(self):
        self.create()
        response = self.call("POST", "/editor/documents/doc-1/operations")
        self.assertEqual(response["status"], 400)

    def test_operations_missing_document_is_404(self):
        response = self.call("POST", "/editor/documents/missing/operations", body=[])
        self.assertEqual(response["status"], 404)

    def test_undo_after_operation(self):
        self.create()
        self.service.apply_operations(
            "doc-1", [{"type": "rename_node", "node_id": "n1", "label": "Changed"}]
        )
        response = self.call("POST", "/editor/documents/doc-1/undo", if_match="2")
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["nodes"][0]["label"], "Start")
        self.assertEqual(response["headers"]["ETag"], "3")

    def test_redo_after_undo(self):
        self.create()
        self.service.apply_operations(
            "doc-1", [{"type": "rename_node", "node_id": "n1", "label": "Changed"}]
        )
        self.service.undo("doc-1")
        response = self.call("POST", "/editor/documents/doc-1/redo", if_match="3")
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["nodes"][0]["label"], "Changed")
        self.assertEqual(response["headers"]["ETag"], "4")

    def test_undo_without_history_is_409(self):
        self.create()
        response = self.call("POST", "/editor/documents/doc-1/undo")
        self.assertEqual(response["status"], 409)
        self.assertEqual(response["json"]["error"]["code"], "NOTHING_TO_UNDO")

    def test_redo_without_history_is_409(self):
        self.create()
        response = self.call("POST", "/editor/documents/doc-1/redo")
        self.assertEqual(response["status"], 409)
        self.assertEqual(response["json"]["error"]["code"], "NOTHING_TO_REDO")

    def test_undo_stale_if_match_is_409(self):
        self.create()
        self.service.apply_operations(
            "doc-1", [{"type": "rename_node", "node_id": "n1", "label": "Changed"}]
        )
        response = self.call("POST", "/editor/documents/doc-1/undo", if_match="1")
        self.assertEqual(response["status"], 409)
        self.assertEqual(self.service.get("doc-1").nodes[0].label, "Changed")

    def test_layout_defaults(self):
        self.create()
        response = self.call("POST", "/editor/documents/doc-1/layout")
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["version"], 2)
        self.assertEqual(response["json"]["nodes"][0]["position"], {"x": 20.0, "y": 20.0})
        self.assertEqual(response["headers"]["ETag"], "2")

    def test_layout_options_mapping(self):
        self.create()
        response = self.call(
            "POST",
            "/editor/documents/doc-1/layout",
            body={"direction": "LR", "layer_gap": 100},
            if_match="1",
        )
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["version"], 2)

    def test_layout_invalid_options_is_422(self):
        self.create()
        response = self.call(
            "POST",
            "/editor/documents/doc-1/layout",
            body={"direction": "BAD"},
        )
        self.assertEqual(response["status"], 422)

    def test_layout_stale_if_match_is_409(self):
        self.create()
        response = self.call(
            "POST", "/editor/documents/doc-1/layout", if_match="2"
        )
        self.assertEqual(response["status"], 409)

    def test_layout_missing_document_is_404(self):
        response = self.call("POST", "/editor/documents/missing/layout")
        self.assertEqual(response["status"], 404)

    def test_compile_returns_summary(self):
        self.create()
        response = self.call("POST", "/editor/documents/doc-1/compile")
        self.assertEqual(response["status"], 200)
        self.assertTrue(response["json"]["ok"])
        self.assertEqual(response["json"]["workflow"]["document_id"], "doc-1")
        self.assertEqual(response["headers"]["ETag"], "1")

    def test_compile_missing_document_is_404(self):
        response = self.call("POST", "/editor/documents/missing/compile")
        self.assertEqual(response["status"], 404)

    def test_lint_returns_diagnostics_envelope(self):
        self.create()
        response = self.call("POST", "/editor/documents/doc-1/lint")
        self.assertEqual(response["status"], 200)
        self.assertTrue(response["json"]["ok"])
        self.assertIsInstance(response["json"]["diagnostics"], list)

    def test_lint_missing_document_is_404(self):
        response = self.call("POST", "/editor/documents/missing/lint")
        self.assertEqual(response["status"], 404)

    def test_duplicate_creates_copy(self):
        self.create(name="Original")
        response = self.call("POST", "/editor/documents/doc-1/duplicate")
        self.assertEqual(response["status"], 201)
        self.assertEqual(response["json"]["id"], "doc-1-copy")
        self.assertEqual(response["json"]["name"], "Original (copy)")
        self.assertEqual(response["headers"]["ETag"], "1")

    def test_duplicate_missing_document_is_404(self):
        response = self.call("POST", "/editor/documents/missing/duplicate")
        self.assertEqual(response["status"], 404)

    def test_duplicate_stale_if_match_is_409(self):
        self.create()
        response = self.call("POST", "/editor/documents/doc-1/duplicate", if_match="2")
        self.assertEqual(response["status"], 409)

    def test_export_native(self):
        self.create()
        response = self.call("GET", "/editor/documents/doc-1/export")
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["format"], "flowforge-editor")
        self.assertEqual(response["json"]["document"]["id"], "doc-1")
        self.assertEqual(response["headers"]["ETag"], "1")

    def test_export_generic(self):
        self.create()
        response = self.call(
            "GET", "/editor/documents/doc-1/export", query="format=generic"
        )
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["format"], "flowforge-generic")

    def test_export_n8n(self):
        self.create()
        response = self.call("GET", "/editor/documents/doc-1/export", query="format=n8n")
        self.assertEqual(response["status"], 200)
        self.assertIn("connections", response["json"])
        self.assertEqual(response["headers"]["ETag"], "1")

    def test_export_alias_format(self):
        self.create()
        response = self.call(
            "GET",
            "/editor/documents/doc-1/export",
            query="format=flowforge-editor",
        )
        self.assertEqual(response["status"], 200)

    def test_export_unknown_format_is_422(self):
        self.create()
        response = self.call(
            "GET", "/editor/documents/doc-1/export", query="format=yaml"
        )
        self.assertEqual(response["status"], 422)

    def test_export_missing_document_is_404(self):
        response = self.call("GET", "/editor/documents/missing/export")
        self.assertEqual(response["status"], 404)

    def test_import_native_payload(self):
        self.create()
        payload = self.service.export_document("doc-1", "native")
        response = self.call("POST", "/editor/import", body=payload)
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["document"]["id"], "doc-1")
        self.assertEqual(response["json"]["version"], 1)
        self.assertEqual(response["headers"]["ETag"], "1")

    def test_import_n8n_autodetect(self):
        self.create()
        payload = self.service.export_document("doc-1", "n8n")
        response = self.call("POST", "/editor/import", body=payload)
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["document"]["id"], "doc-1")

    def test_import_with_query_format(self):
        self.create()
        payload = self.service.export_document("doc-1", "generic")
        payload.pop("format", None)
        response = self.call("POST", "/editor/import", body=payload, query="format=generic")
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["document"]["id"], "doc-1")

    def test_import_wrapper_data_and_format(self):
        response = self.call(
            "POST",
            "/editor/import",
            body={"format": "native", "data": document_data("wrapped-1")},
        )
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["document"]["id"], "wrapped-1")

    def test_import_raw_native_document(self):
        response = self.call("POST", "/editor/import", body=document_data("raw-1"))
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["json"]["document"]["id"], "raw-1")

    def test_import_new_document_is_stored(self):
        response = self.call("POST", "/editor/import", body=document_data("stored-1"))
        self.assertEqual(response["status"], 200)
        fetched = self.call("GET", "/editor/documents/stored-1")
        self.assertEqual(fetched["status"], 200)
        self.assertEqual(fetched["json"]["name"], "Demo")

    def test_lint_includes_document_etag(self):
        self.create()
        response = self.call("POST", "/editor/documents/doc-1/lint")
        self.assertEqual(response["headers"]["ETag"], "1")

    def test_import_invalid_json_is_400(self):
        response = self.call("POST", "/editor/import", raw_body=b"{")
        self.assertEqual(response["status"], 400)

    def test_import_empty_body_is_400(self):
        response = self.call("POST", "/editor/import")
        self.assertEqual(response["status"], 400)

    def test_import_invalid_format_is_422(self):
        response = self.call(
            "POST", "/editor/import", body=document_data(), query="format=xml"
        )
        self.assertEqual(response["status"], 422)

    def test_invalid_content_length_is_400(self):
        response = self.call(
            "POST", "/editor/documents", body=document_data(), content_length="bad"
        )
        self.assertEqual(response["status"], 400)

    def test_unknown_route_is_404(self):
        response = self.call("GET", "/editor/unknown")
        self.assertEqual(response["status"], 404)
        self.assertIn("error", response["json"])

    def test_unknown_document_action_is_404(self):
        self.create()
        response = self.call("POST", "/editor/documents/doc-1/explode")
        self.assertEqual(response["status"], 404)

    def test_unsupported_method_is_405_with_allow(self):
        self.create()
        response = self.call("PATCH", "/editor/documents/doc-1")
        self.assertEqual(response["status"], 405)
        self.assertEqual(response["headers"]["Allow"], "GET, PUT, DELETE")
        self.assertEqual(response["json"]["error"]["code"], "METHOD_NOT_ALLOWED")

    def test_collection_delete_is_405(self):
        response = self.call("DELETE", "/editor/documents")
        self.assertEqual(response["status"], 405)
        self.assertEqual(response["headers"]["Allow"], "GET, POST")

    def test_import_get_is_405(self):
        response = self.call("GET", "/editor/import")
        self.assertEqual(response["status"], 405)

    def test_export_post_is_405(self):
        self.create()
        response = self.call("POST", "/editor/documents/doc-1/export", body={})
        self.assertEqual(response["status"], 405)
        self.assertEqual(response["headers"]["Allow"], "GET")

    def test_unexpected_service_error_is_500_envelope(self):
        class BrokenService:
            def get(self, *args, **kwargs):
                raise RuntimeError("boom")

        app = make_editor_app(BrokenService())
        captured = {}

        def start_response(status, headers, exc_info=None):
            captured["status"] = status

        environ = {
            "REQUEST_METHOD": "GET",
            "PATH_INFO": "/editor/documents/broken",
            "QUERY_STRING": "",
            "wsgi.input": io.BytesIO(b""),
            "CONTENT_LENGTH": "0",
        }
        body = json.loads(b"".join(app(environ, start_response)))
        self.assertTrue(captured["status"].startswith("500 "))
        self.assertEqual(body["error"]["code"], "INTERNAL_ERROR")


if __name__ == "__main__":
    unittest.main()

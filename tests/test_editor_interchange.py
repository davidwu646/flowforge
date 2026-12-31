import copy
import hashlib
import json
import unittest

from flowforge.editor import (
    GENERIC_FORMAT,
    NATIVE_FORMAT,
    EditorSerializationError,
    document_from_dict,
    export_generic,
    export_n8n,
    export_native,
    import_generic,
    import_n8n,
    import_native,
)


def _node(
    node_id,
    *,
    node_type="generic",
    label="",
    x=0,
    y=0,
    config=None,
    inputs=(),
    outputs=(),
    disabled=False,
    notes="",
):
    return {
        "id": node_id,
        "type": node_type,
        "label": label,
        "position": {"x": x, "y": y},
        "config": copy.deepcopy(config or {}),
        "inputs": [{"id": port_id} for port_id in inputs],
        "outputs": [{"id": port_id} for port_id in outputs],
        "disabled": disabled,
        "notes": notes,
    }


def _edge(
    edge_id,
    source,
    target,
    source_port="out",
    target_port="in",
    *,
    label="",
    condition=None,
):
    return {
        "id": edge_id,
        "source": source,
        "target": target,
        "source_port": source_port,
        "target_port": target_port,
        "label": label,
        "condition": condition,
    }


def _doc(nodes=None, edges=None, groups=None, *, doc_id="doc-1", name="Document", version=1, metadata=None):
    nodes = copy.deepcopy(list(nodes or []))
    edges = copy.deepcopy(list(edges or []))
    by_id = {node["id"]: node for node in nodes}
    for edge in edges:
        source = by_id.get(edge["source"])
        target = by_id.get(edge["target"])
        if source is not None:
            source.setdefault("outputs", [])
            if not any(port.get("id") == edge["source_port"] for port in source["outputs"]):
                source["outputs"].append({"id": edge["source_port"]})
        if target is not None:
            target.setdefault("inputs", [])
            if not any(port.get("id") == edge["target_port"] for port in target["inputs"]):
                target["inputs"].append({"id": edge["target_port"]})
    raw = {
        "id": doc_id,
        "name": name,
        "version": version,
        "nodes": nodes,
        "edges": edges,
        "groups": copy.deepcopy(list(groups or [])),
        "metadata": copy.deepcopy(metadata or {}),
    }
    return document_from_dict(raw)


def _simple_doc(**config):
    return _doc(
        [
            _node("n1", node_type="webhook", label="Start", x=12, y=34, config=config or {"method": "POST"}),
            _node("n2", node_type="code", label="Run", x=220, y=90, config={"source": "return item"}),
        ],
        [_edge("e1", "n1", "n2")],
        groups=[{"id": "g1", "label": "Main", "node_ids": ["n1", "n2"], "color": "#123456", "collapsed": False}],
        metadata={"owner": "team-a"},
    )


class NativeInterchangeTests(unittest.TestCase):
    def test_export_native_envelope_fields(self):
        payload = export_native(_simple_doc())
        self.assertEqual(payload["format"], NATIVE_FORMAT)
        self.assertIn("schema_version", payload)
        self.assertIn("exported_at", payload)
        self.assertIn("checksum", payload)
        self.assertIsInstance(payload["document"], dict)

    def test_native_checksum_is_sha256_hex(self):
        payload = export_native(_simple_doc())
        self.assertEqual(len(payload["checksum"]), 64)
        int(payload["checksum"], 16)

    def test_native_checksum_matches_canonical_document(self):
        payload = export_native(_simple_doc())
        canonical = json.dumps(
            payload["document"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        self.assertEqual(
            payload["checksum"],
            hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        )

    def test_native_exported_at_is_utc_iso(self):
        payload = export_native(_simple_doc())
        self.assertTrue(payload["exported_at"].endswith("Z"))

    def test_native_roundtrip_nodes(self):
        original = _simple_doc()
        result = import_native(export_native(original))
        self.assertEqual(result.document.nodes, original.nodes)

    def test_native_roundtrip_edges(self):
        original = _simple_doc()
        result = import_native(export_native(original))
        self.assertEqual(result.document.edges, original.edges)

    def test_native_roundtrip_groups(self):
        original = _simple_doc()
        result = import_native(export_native(original))
        self.assertEqual(result.document.groups, original.groups)

    def test_native_roundtrip_metadata(self):
        original = _simple_doc()
        result = import_native(export_native(original))
        self.assertEqual(result.document.metadata, original.metadata)

    def test_native_roundtrip_document_id_and_name(self):
        original = _simple_doc()
        result = import_native(export_native(original))
        self.assertEqual(result.document.id, original.id)
        self.assertEqual(result.document.name, original.name)

    def test_native_roundtrip_from_json_string(self):
        original = _simple_doc()
        result = import_native(json.dumps(export_native(original)))
        self.assertEqual(result.document, original)

    def test_native_checksum_tamper_label_raises(self):
        payload = export_native(_simple_doc())
        payload["document"]["nodes"][0]["label"] = "Tampered"
        with self.assertRaises(EditorSerializationError):
            import_native(payload)

    def test_native_checksum_tamper_config_raises(self):
        payload = export_native(_simple_doc())
        payload["document"]["nodes"][0]["config"]["method"] = "GET"
        with self.assertRaises(EditorSerializationError):
            import_native(payload)

    def test_native_checksum_tamper_document_id_raises(self):
        payload = export_native(_simple_doc())
        payload["document"]["id"] = "other"
        with self.assertRaises(EditorSerializationError):
            import_native(payload)

    def test_native_checksum_tamper_checksum_raises(self):
        payload = export_native(_simple_doc())
        payload["checksum"] = "0" * 64
        with self.assertRaises(EditorSerializationError):
            import_native(payload)

    def test_native_missing_checksum_raises(self):
        payload = export_native(_simple_doc())
        del payload["checksum"]
        with self.assertRaises(EditorSerializationError):
            import_native(payload)

    def test_native_missing_document_raises(self):
        payload = export_native(_simple_doc())
        del payload["document"]
        with self.assertRaises(EditorSerializationError):
            import_native(payload)

    def test_native_wrong_format_raises(self):
        payload = export_native(_simple_doc())
        payload["format"] = "something-else"
        with self.assertRaises(EditorSerializationError):
            import_native(payload)

    def test_native_invalid_payload_type_raises(self):
        with self.assertRaises(EditorSerializationError):
            import_native(42)

    def test_native_invalid_json_raises(self):
        with self.assertRaises(EditorSerializationError):
            import_native("{not-json")

    def test_native_schema_mismatch_warns(self):
        payload = export_native(_simple_doc())
        payload["schema_version"] = 999
        result = import_native(payload)
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("999", result.warnings[0])

    def test_native_strips_api_key_and_reports_path(self):
        payload = export_native(_simple_doc(api_key="secret"))
        self.assertNotIn("api_key", payload["document"]["nodes"][0]["config"])
        self.assertIn("nodes[0].config.api_key", payload["stripped_fields"])

    def test_native_strips_camel_case_api_key(self):
        payload = export_native(_simple_doc(apiKey="secret"))
        self.assertNotIn("apiKey", payload["document"]["nodes"][0]["config"])
        self.assertIn("nodes[0].config.apiKey", payload["stripped_fields"])

    def test_native_strips_credentials_mapping(self):
        payload = export_native(_simple_doc(credentials={"user": "u", "pass": "p"}))
        self.assertNotIn("credentials", payload["document"]["nodes"][0]["config"])
        self.assertIn("nodes[0].config.credentials", payload["stripped_fields"])

    def test_native_strips_password_secret_token(self):
        payload = export_native(
            _simple_doc(password="p", secret="s", token="t")
        )
        config = payload["document"]["nodes"][0]["config"]
        self.assertEqual(config, {})
        for key in ("password", "secret", "token"):
            self.assertIn(f"nodes[0].config.{key}", payload["stripped_fields"])

    def test_native_strips_nested_sensitive_keys(self):
        payload = export_native(
            _simple_doc(headers={"x-password": "hidden", "accept": "json"})
        )
        headers = payload["document"]["nodes"][0]["config"]["headers"]
        self.assertEqual(headers, {"accept": "json"})
        self.assertIn("nodes[0].config.headers.x-password", payload["stripped_fields"])

    def test_native_strips_list_entries(self):
        payload = export_native(
            _simple_doc(accounts=[{"name": "a", "token": "x"}, {"name": "b"}])
        )
        accounts = payload["document"]["nodes"][0]["config"]["accounts"]
        self.assertEqual(accounts, [{"name": "a"}, {"name": "b"}])
        self.assertIn("nodes[0].config.accounts[0].token", payload["stripped_fields"])

    def test_native_keeps_safe_config_values(self):
        payload = export_native(
            _simple_doc(monkey="ok", author="ok", tokens_used=3, keyName="ok")
        )
        self.assertEqual(
            payload["document"]["nodes"][0]["config"],
            {"monkey": "ok", "author": "ok", "tokens_used": 3, "keyName": "ok"},
        )

    def test_native_import_reports_payload_stripped_fields(self):
        payload = export_native(_simple_doc(token="secret"))
        result = import_native(payload)
        self.assertIn("nodes[0].config.token", result.stripped_fields)

    def test_native_import_strips_external_secret_with_valid_checksum(self):
        payload = export_native(_simple_doc())
        payload["document"]["nodes"][0]["config"]["secret"] = "leak"
        canonical = json.dumps(
            payload["document"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        payload["checksum"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        result = import_native(payload)
        self.assertNotIn("secret", result.document.nodes[0].config)
        self.assertIn("nodes[0].config.secret", result.stripped_fields)

    def test_native_export_does_not_mutate_document(self):
        original = _simple_doc(api_key="secret")
        export_native(original)
        self.assertEqual(original.nodes[0].config["api_key"], "secret")


class GenericInterchangeTests(unittest.TestCase):
    def test_generic_format_marker(self):
        payload = export_generic(_simple_doc())
        self.assertEqual(payload["format"], GENERIC_FORMAT)

    def test_generic_node_required_fields(self):
        payload = export_generic(_simple_doc())
        self.assertEqual(
            set(payload["nodes"][0]),
            {"id", "type", "label", "x", "y", "data"},
        )

    def test_generic_edge_required_fields(self):
        payload = export_generic(_simple_doc())
        self.assertEqual(
            set(payload["edges"][0]),
            {"id", "source", "target", "source_port", "target_port"},
        )

    def test_generic_coordinates_are_flattened(self):
        payload = export_generic(_simple_doc())
        self.assertEqual(payload["nodes"][0]["x"], 12)
        self.assertEqual(payload["nodes"][0]["y"], 34)

    def test_generic_roundtrip_nodes(self):
        original = _simple_doc()
        result = import_generic(export_generic(original))
        self.assertEqual(result.document.nodes, original.nodes)

    def test_generic_roundtrip_edges(self):
        original = _simple_doc()
        result = import_generic(export_generic(original))
        self.assertEqual(result.document.edges, original.edges)

    def test_generic_roundtrip_groups(self):
        original = _simple_doc()
        result = import_generic(export_generic(original))
        self.assertEqual(result.document.groups, original.groups)

    def test_generic_roundtrip_metadata(self):
        original = _simple_doc()
        result = import_generic(export_generic(original))
        self.assertEqual(result.document.metadata, original.metadata)

    def test_generic_roundtrip_document_identity(self):
        original = _simple_doc()
        result = import_generic(export_generic(original))
        self.assertEqual(result.document.id, original.id)
        self.assertEqual(result.document.name, original.name)

    def test_generic_roundtrip_config(self):
        original = _simple_doc(method="POST", nested={"answer": 42})
        result = import_generic(export_generic(original))
        self.assertEqual(result.document.nodes[0].config, original.nodes[0].config)

    def test_generic_import_minimal_payload(self):
        payload = {
            "nodes": [{"id": "a", "type": "webhook", "label": "A", "x": 1, "y": 2, "data": {}}],
            "edges": [],
        }
        result = import_generic(payload)
        self.assertEqual(result.document.id, "generic-import")
        self.assertEqual(len(result.document.nodes), 1)

    def test_generic_import_default_ports(self):
        payload = {
            "nodes": [
                {"id": "a", "type": "webhook", "label": "A", "x": 0, "y": 0, "data": {}},
                {"id": "b", "type": "code", "label": "B", "x": 10, "y": 0, "data": {}},
            ],
            "edges": [{"id": "e", "source": "a", "target": "b"}],
        }
        result = import_generic(payload)
        self.assertEqual(result.document.edges[0].source_port, "out")
        self.assertEqual(result.document.edges[0].target_port, "in")

    def test_generic_import_from_json_string(self):
        payload = json.dumps(export_generic(_simple_doc()))
        result = import_generic(payload)
        self.assertEqual(len(result.document.nodes), 2)

    def test_generic_export_strips_sensitive_data(self):
        payload = export_generic(_simple_doc(api_key="secret", nested={"token": "x"}))
        self.assertEqual(payload["nodes"][0]["data"], {"nested": {}})
        self.assertIn("nodes[0].config.api_key", payload["stripped_fields"])
        self.assertIn("nodes[0].config.nested.token", payload["stripped_fields"])

    def test_generic_import_strips_external_secret(self):
        payload = export_generic(_simple_doc())
        payload["nodes"][0]["data"]["password"] = "leak"
        result = import_generic(payload)
        self.assertNotIn("password", result.document.nodes[0].config)
        self.assertIn("nodes[0].config.password", result.stripped_fields)

    def test_generic_payload_stripped_fields_are_carried(self):
        payload = export_generic(_simple_doc(secret="s"))
        result = import_generic(payload)
        self.assertIn("nodes[0].config.secret", result.stripped_fields)

    def test_generic_missing_node_id_raises(self):
        payload = {"nodes": [{"type": "generic", "x": 0, "y": 0, "data": {}}], "edges": []}
        with self.assertRaises(EditorSerializationError):
            import_generic(payload)

    def test_generic_missing_node_type_defaults_with_warning(self):
        payload = {"nodes": [{"id": "n", "x": 0, "y": 0, "data": {}}], "edges": []}
        result = import_generic(payload)
        self.assertEqual(result.document.nodes[0].type, "generic")
        self.assertTrue(result.warnings)

    def test_generic_non_mapping_node_raises(self):
        with self.assertRaises(EditorSerializationError):
            import_generic({"nodes": ["bad"], "edges": []})

    def test_generic_non_mapping_data_raises(self):
        payload = {"nodes": [{"id": "n", "type": "generic", "x": 0, "y": 0, "data": []}], "edges": []}
        with self.assertRaises(EditorSerializationError):
            import_generic(payload)

    def test_generic_non_numeric_coordinate_raises(self):
        payload = {"nodes": [{"id": "n", "type": "generic", "x": "left", "y": 0, "data": {}}], "edges": []}
        with self.assertRaises(EditorSerializationError):
            import_generic(payload)

    def test_generic_missing_edge_endpoint_raises(self):
        payload = {
            "nodes": [{"id": "a", "type": "generic", "x": 0, "y": 0, "data": {}}],
            "edges": [{"id": "e", "source": "a"}],
        }
        with self.assertRaises(EditorSerializationError):
            import_generic(payload)

    def test_generic_invalid_edges_container_raises(self):
        with self.assertRaises(EditorSerializationError):
            import_generic({"nodes": [], "edges": "bad"})

    def test_generic_invalid_document_metadata_raises(self):
        with self.assertRaises(EditorSerializationError):
            import_generic({"document": "bad", "nodes": [], "edges": []})

    def test_generic_unknown_keys_are_ignored(self):
        payload = export_generic(_simple_doc())
        payload["nodes"][0]["future"] = True
        result = import_generic(payload)
        self.assertEqual(len(result.document.nodes), 2)

    def test_generic_roundtrip_from_json_value(self):
        original = _simple_doc()
        json.dumps(export_generic(original))
        result = import_generic(json.loads(json.dumps(export_generic(original))))
        self.assertEqual(result.document.edges[0].id, original.edges[0].id)


class N8nInterchangeTests(unittest.TestCase):
    def test_n8n_export_top_level_shape(self):
        payload = export_n8n(_simple_doc())
        self.assertIn("name", payload)
        self.assertIn("nodes", payload)
        self.assertIn("connections", payload)

    def test_n8n_node_required_fields(self):
        payload = export_n8n(_simple_doc())
        self.assertEqual(set(payload["nodes"][0]), {"name", "type", "position", "parameters"})

    def test_n8n_position_is_pair(self):
        payload = export_n8n(_simple_doc())
        self.assertEqual(payload["nodes"][0]["position"], [12, 34])

    def test_n8n_known_type_mapping(self):
        payload = export_n8n(_simple_doc())
        self.assertEqual(payload["nodes"][0]["type"], "n8n-nodes-base.webhook")
        self.assertEqual(payload["nodes"][1]["type"], "n8n-nodes-base.code")

    def test_n8n_http_type_mapping(self):
        document = _doc([_node("n", node_type="http", label="HTTP")])
        payload = export_n8n(document)
        self.assertEqual(payload["nodes"][0]["type"], "n8n-nodes-base.httpRequest")

    def test_n8n_node_names_are_unique(self):
        document = _doc(
            [
                _node("n1", label="Same"),
                _node("n2", label="Same"),
                _node("n3", label="Same"),
            ]
        )
        names = [node["name"] for node in export_n8n(document)["nodes"]]
        self.assertEqual(names, ["Same", "Same (2)", "Same (3)"])

    def test_n8n_empty_label_uses_node_id(self):
        document = _doc([_node("node-alpha", label="")])
        self.assertEqual(export_n8n(document)["nodes"][0]["name"], "node-alpha")

    def test_n8n_connection_shape(self):
        payload = export_n8n(_simple_doc())
        connection = payload["connections"]["Start"]["main"][0][0]
        self.assertEqual(connection, {"node": "Run", "type": "main", "index": 0})

    def test_n8n_connections_use_unique_names(self):
        document = _doc(
            [_node("n1", label="Same"), _node("n2", label="Same")],
            [_edge("e1", "n1", "n2")],
        )
        connections = export_n8n(document)["connections"]
        self.assertIn("Same", connections)
        self.assertEqual(connections["Same"]["main"][0][0]["node"], "Same (2)")

    def test_n8n_multiple_targets_share_output_list(self):
        document = _doc(
            [_node("a", label="A"), _node("b", label="B"), _node("c", label="C")],
            [_edge("e1", "a", "b"), _edge("e2", "a", "c")],
        )
        main = export_n8n(document)["connections"]["A"]["main"]
        self.assertEqual(len(main), 1)
        self.assertEqual([item["node"] for item in main[0]], ["B", "C"])

    def test_n8n_multiple_output_indexes(self):
        document = _doc(
            [
                _node("a", label="A", outputs=("out", "out2")),
                _node("b", label="B"),
                _node("c", label="C"),
            ],
            [_edge("e1", "a", "b", "out"), _edge("e2", "a", "c", "out2")],
        )
        main = export_n8n(document)["connections"]["A"]["main"]
        self.assertEqual(len(main), 2)
        self.assertEqual(main[0][0]["node"], "B")
        self.assertEqual(main[1][0]["node"], "C")

    def test_n8n_roundtrip_nodes(self):
        original = _simple_doc()
        result = import_n8n(export_n8n(original))
        self.assertEqual(result.document.nodes, original.nodes)

    def test_n8n_roundtrip_edges(self):
        original = _simple_doc()
        result = import_n8n(export_n8n(original))
        self.assertEqual(result.document.edges, original.edges)

    def test_n8n_roundtrip_groups(self):
        original = _simple_doc()
        result = import_n8n(export_n8n(original))
        self.assertEqual(result.document.groups, original.groups)

    def test_n8n_roundtrip_metadata(self):
        original = _simple_doc()
        result = import_n8n(export_n8n(original))
        self.assertEqual(result.document.metadata, original.metadata)

    def test_n8n_roundtrip_config(self):
        original = _simple_doc(method="POST", retries=3)
        result = import_n8n(export_n8n(original))
        self.assertEqual(result.document.nodes[0].config, original.nodes[0].config)

    def test_n8n_roundtrip_document_identity(self):
        original = _simple_doc()
        result = import_n8n(export_n8n(original))
        self.assertEqual(result.document.id, original.id)
        self.assertEqual(result.document.name, original.name)

    def test_n8n_roundtrip_from_json_string(self):
        original = _simple_doc()
        result = import_n8n(json.dumps(export_n8n(original)))
        self.assertEqual(result.document.nodes, original.nodes)

    def test_n8n_import_unknown_type_becomes_generic(self):
        payload = {
            "nodes": [
                {"name": "Mystery", "type": "vendor.custom", "position": [1, 2], "parameters": {}}
            ],
            "connections": {},
        }
        result = import_n8n(payload)
        self.assertEqual(result.document.nodes[0].type, "generic")

    def test_n8n_import_unknown_type_adds_warning(self):
        payload = {
            "nodes": [
                {"name": "Mystery", "type": "vendor.custom", "position": [1, 2], "parameters": {}}
            ],
            "connections": {},
        }
        result = import_n8n(payload)
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("vendor.custom", result.warnings[0])

    def test_n8n_import_unknown_node_is_retained(self):
        payload = {
            "nodes": [
                {"name": "Mystery", "type": "vendor.custom", "position": [1, 2], "parameters": {}}
            ],
            "connections": {},
        }
        result = import_n8n(payload)
        self.assertEqual(len(result.document.nodes), 1)

    def test_n8n_import_known_type(self):
        payload = {
            "nodes": [
                {"name": "Hook", "type": "n8n-nodes-base.webhook", "position": [1, 2], "parameters": {}}
            ],
            "connections": {},
        }
        result = import_n8n(payload)
        self.assertEqual(result.document.nodes[0].type, "webhook")
        self.assertEqual(result.warnings, ())

    def test_n8n_import_label_defaults_to_name(self):
        payload = {
            "nodes": [{"name": "Hook", "type": "n8n-nodes-base.webhook", "parameters": {}}],
            "connections": {},
        }
        result = import_n8n(payload)
        self.assertEqual(result.document.nodes[0].label, "Hook")

    def test_n8n_import_missing_position_defaults_zero(self):
        payload = {
            "nodes": [{"name": "Hook", "type": "n8n-nodes-base.webhook", "parameters": {}}],
            "connections": {},
        }
        result = import_n8n(payload)
        self.assertEqual((result.document.nodes[0].position.x, result.document.nodes[0].position.y), (0, 0))

    def test_n8n_import_empty_workflow(self):
        result = import_n8n({"name": "Empty", "nodes": [], "connections": {}})
        self.assertEqual(result.document.name, "Empty")
        self.assertEqual(result.document.nodes, ())

    def test_n8n_export_strips_sensitive_parameters(self):
        payload = export_n8n(_simple_doc(token="secret", nested={"password": "p", "ok": 1}))
        parameters = payload["nodes"][0]["parameters"]
        self.assertEqual(parameters, {"nested": {"ok": 1}})
        self.assertIn("nodes[0].config.token", payload["stripped_fields"])
        self.assertIn("nodes[0].config.nested.password", payload["stripped_fields"])

    def test_n8n_import_strips_external_secret(self):
        payload = {
            "nodes": [
                {"name": "Hook", "type": "n8n-nodes-base.webhook", "parameters": {"apiKey": "x"}}
            ],
            "connections": {},
        }
        result = import_n8n(payload)
        self.assertNotIn("apiKey", result.document.nodes[0].config)
        self.assertIn("nodes[0].config.apiKey", result.stripped_fields)

    def test_n8n_payload_stripped_fields_are_carried(self):
        payload = export_n8n(_simple_doc(secret="s"))
        result = import_n8n(payload)
        self.assertIn("nodes[0].config.secret", result.stripped_fields)

    def test_n8n_invalid_nodes_raises(self):
        with self.assertRaises(EditorSerializationError):
            import_n8n({"nodes": "bad", "connections": {}})

    def test_n8n_invalid_connections_raises(self):
        payload = {"nodes": [], "connections": []}
        with self.assertRaises(EditorSerializationError):
            import_n8n(payload)

    def test_n8n_connection_missing_source_raises(self):
        payload = {
            "nodes": [{"name": "A", "type": "n8n-nodes-base.webhook", "parameters": {}}],
            "connections": {"Missing": {"main": [[{"node": "A", "type": "main", "index": 0}]]}},
        }
        with self.assertRaises(EditorSerializationError):
            import_n8n(payload)

    def test_n8n_connection_missing_target_raises(self):
        payload = {
            "nodes": [{"name": "A", "type": "n8n-nodes-base.webhook", "parameters": {}}],
            "connections": {"A": {"main": [[{"node": "Missing", "type": "main", "index": 0}]]}},
        }
        with self.assertRaises(EditorSerializationError):
            import_n8n(payload)

    def test_n8n_invalid_position_raises(self):
        payload = {
            "nodes": [{"name": "A", "type": "n8n-nodes-base.webhook", "position": [1], "parameters": {}}],
            "connections": {},
        }
        with self.assertRaises(EditorSerializationError):
            import_n8n(payload)

    def test_n8n_invalid_target_index_raises(self):
        payload = {
            "nodes": [
                {"name": "A", "type": "n8n-nodes-base.webhook", "parameters": {}},
                {"name": "B", "type": "n8n-nodes-base.code", "parameters": {}},
            ],
            "connections": {"A": {"main": [[{"node": "B", "type": "main", "index": -1}]]}},
        }
        with self.assertRaises(EditorSerializationError):
            import_n8n(payload)

    def test_n8n_duplicate_input_names_warn(self):
        payload = {
            "nodes": [
                {"name": "Same", "type": "n8n-nodes-base.webhook", "parameters": {}},
                {"name": "Same", "type": "n8n-nodes-base.code", "parameters": {}},
            ],
            "connections": {},
        }
        result = import_n8n(payload)
        self.assertEqual(len(result.document.nodes), 2)
        self.assertTrue(any("duplicate" in warning for warning in result.warnings))

    def test_n8n_non_main_connection_warns(self):
        payload = {
            "nodes": [
                {"name": "A", "type": "n8n-nodes-base.webhook", "parameters": {}},
                {"name": "B", "type": "n8n-nodes-base.code", "parameters": {}},
            ],
            "connections": {"A": {"main": [[{"node": "B", "type": "ai", "index": 0}]]}},
        }
        result = import_n8n(payload)
        self.assertTrue(any("unsupported type" in warning for warning in result.warnings))

    def test_n8n_import_synthesizes_ports(self):
        payload = {
            "nodes": [
                {"name": "A", "type": "n8n-nodes-base.webhook", "parameters": {}},
                {"name": "B", "type": "n8n-nodes-base.code", "parameters": {}},
            ],
            "connections": {"A": {"main": [[{"node": "B", "type": "main", "index": 0}]]}},
        }
        result = import_n8n(payload)
        self.assertEqual(result.document.edges[0].source_port, "out")
        self.assertEqual(result.document.nodes[0].outputs[0].id, "out")

    def test_n8n_roundtrip_second_target_port(self):
        document = _doc(
            [
                _node("a", label="A"),
                _node("b", label="B", inputs=("in", "in2")),
            ],
            [_edge("e1", "a", "b", "out", "in2")],
        )
        payload = export_n8n(document)
        self.assertEqual(payload["connections"]["A"]["main"][0][0]["index"], 1)
        result = import_n8n(payload)
        self.assertEqual(result.document.edges[0].target_port, "in2")

    def test_n8n_export_does_not_mutate_document(self):
        original = _simple_doc(token="secret")
        export_n8n(original)
        self.assertEqual(original.nodes[0].config["token"], "secret")

    def test_n8n_export_parameters_are_copied(self):
        document = _simple_doc(nested={"answer": 42})
        payload = export_n8n(document)
        payload["nodes"][0]["parameters"]["nested"]["answer"] = 0
        self.assertEqual(document.nodes[0].config["nested"]["answer"], 42)


if __name__ == "__main__":
    unittest.main()

import unittest

from flowforge.editor import (
    CompileResult,
    CompiledWorkflow,
    Diagnostic,
    EditorDocument,
    EditorEdge,
    EditorNode,
    EditorPort,
    Point,
    Size,
    compile_document,
    document_hash,
)


def make_node(
    node_id,
    *,
    x=0.0,
    y=0.0,
    label="",
    disabled=False,
    config=None,
    inputs=None,
):
    return EditorNode(
        id=node_id,
        type="task",
        label=label,
        disabled=disabled,
        position=Point(x, y),
        size=Size(10.0, 10.0),
        config=config or {},
        inputs=tuple(inputs) if inputs is not None else (EditorPort(id="in"),),
        outputs=(EditorPort(id="out"),),
    )


def make_edge(edge_id, source, target, *, source_port="out", target_port="in"):
    return EditorEdge(
        id=edge_id,
        source=source,
        target=target,
        source_port=source_port,
        target_port=target_port,
    )


def make_doc(nodes=(), edges=(), *, doc_id="doc", version=1):
    return EditorDocument(
        id=doc_id,
        version=version,
        nodes=tuple(nodes),
        edges=tuple(edges),
    )


def chain_nodes(*node_ids, disabled=()):
    disabled_ids = set(disabled)
    return tuple(
        make_node(
            node_id,
            x=index * 100.0,
            disabled=node_id in disabled_ids,
        )
        for index, node_id in enumerate(node_ids)
    )


def chain_doc(*node_ids, disabled=(), doc_id="doc", version=1):
    nodes = chain_nodes(*node_ids, disabled=disabled)
    edges = tuple(
        make_edge(f"e{index}", source, target)
        for index, (source, target) in enumerate(
            zip(node_ids, node_ids[1:]),
            start=1,
        )
    )
    return make_doc(nodes, edges, doc_id=doc_id, version=version)


def codes(diagnostics):
    return [diagnostic.code for diagnostic in diagnostics]


class CompileCoreTests(unittest.TestCase):
    def test_compile_simple_chain_is_ok(self):
        result = compile_document(chain_doc("a", "b", "c"))
        self.assertTrue(result.ok)

    def test_compile_success_has_workflow(self):
        result = compile_document(chain_doc("a", "b"))
        self.assertIsNotNone(result.workflow)

    def test_compile_order_is_topological(self):
        result = compile_document(chain_doc("a", "b", "c"))
        self.assertEqual(result.workflow.order, ("a", "b", "c"))

    def test_compile_preserves_document_id(self):
        result = compile_document(chain_doc("a", "b", doc_id="workflow-1"))
        self.assertEqual(result.workflow.document_id, "workflow-1")

    def test_compile_preserves_document_version(self):
        result = compile_document(chain_doc("a", "b", version=7))
        self.assertEqual(result.workflow.document_version, 7)

    def test_compile_dependencies_are_direct_only(self):
        result = compile_document(chain_doc("a", "b", "c"))
        self.assertEqual(result.workflow.dependencies["c"], ("b",))

    def test_compile_entry_nodes(self):
        result = compile_document(chain_doc("a", "b", "c"))
        self.assertEqual(result.workflow.entry_nodes, ("a",))

    def test_compile_exit_nodes(self):
        result = compile_document(chain_doc("a", "b", "c"))
        self.assertEqual(result.workflow.exit_nodes, ("c",))

    def test_compile_node_configs(self):
        nodes = (
            make_node("a", config={"value": 1}),
            make_node("b", x=100, config={"value": 2}),
        )
        document = make_doc(nodes, (make_edge("e1", "a", "b"),))
        result = compile_document(document)
        self.assertEqual(result.workflow.node_configs["a"], {"value": 1})
        self.assertEqual(result.workflow.node_configs["b"], {"value": 2})

    def test_compile_node_configs_exclude_inactive_keys(self):
        document = chain_doc("a", "b")
        result = compile_document(document)
        self.assertEqual(set(result.workflow.node_configs), {"a", "b"})

    def test_compile_source_hash_matches_document_hash(self):
        document = chain_doc("a", "b")
        result = compile_document(document)
        self.assertEqual(result.workflow.source_hash, document_hash(document))

    def test_compile_source_hash_is_deterministic(self):
        document = chain_doc("a", "b")
        first = compile_document(document).workflow.source_hash
        second = compile_document(document).workflow.source_hash
        self.assertEqual(first, second)

    def test_compile_source_hash_changes_with_config(self):
        nodes_one = (
            make_node("a", config={"v": 1}),
            make_node("b", x=100, config={"v": 1}),
        )
        nodes_two = (
            make_node("a", config={"v": 2}),
            make_node("b", x=100, config={"v": 1}),
        )
        first = compile_document(
            make_doc(nodes_one, (make_edge("e1", "a", "b"),))
        ).workflow.source_hash
        second = compile_document(
            make_doc(nodes_two, (make_edge("e1", "a", "b"),))
        ).workflow.source_hash
        self.assertNotEqual(first, second)

    def test_compile_kahn_order_is_lexicographic(self):
        document = make_doc(
            chain_nodes("d", "c", "b", "a"),
            (make_edge("e1", "b", "d"), make_edge("e2", "a", "d")),
        )
        self.assertEqual(compile_document(document).workflow.order, ("a", "b", "c", "d"))

    def test_compile_multiple_roots_are_sorted(self):
        document = make_doc(chain_nodes("c", "a", "b"))
        self.assertEqual(compile_document(document).workflow.order, ("a", "b", "c"))

    def test_compile_diamond_is_topological(self):
        document = make_doc(
            chain_nodes("a", "b", "c", "d"),
            (
                make_edge("e1", "a", "b"),
                make_edge("e2", "a", "c"),
                make_edge("e3", "b", "d"),
                make_edge("e4", "c", "d"),
            ),
        )
        self.assertEqual(compile_document(document).workflow.order, ("a", "b", "c", "d"))

    def test_compile_dependencies_are_sorted(self):
        document = make_doc(
            chain_nodes("c", "b", "a"),
            (make_edge("e1", "b", "c"), make_edge("e2", "a", "c")),
        )
        self.assertEqual(compile_document(document).workflow.dependencies["c"], ("a", "b"))

    def test_compile_entries_and_exits_are_sorted(self):
        document = make_doc(
            chain_nodes("e", "c", "a", "d", "b"),
            (make_edge("e1", "b", "e"),),
        )
        workflow = compile_document(document).workflow
        self.assertEqual(workflow.entry_nodes, ("a", "b", "c", "d"))
        self.assertEqual(workflow.exit_nodes, ("a", "c", "d", "e"))

    def test_compile_disconnected_components(self):
        document = make_doc(
            chain_nodes("a", "b", "c", "d"),
            (make_edge("e1", "a", "b"), make_edge("e2", "c", "d")),
        )
        workflow = compile_document(document).workflow
        self.assertEqual(workflow.entry_nodes, ("a", "c"))
        self.assertEqual(workflow.exit_nodes, ("b", "d"))

    def test_compile_parallel_edges_deduplicate_dependencies(self):
        nodes = (
            make_node("a"),
            make_node(
                "b",
                x=100,
                inputs=(EditorPort(id="in"), EditorPort(id="in2")),
            ),
        )
        document = make_doc(
            nodes,
            (
                make_edge("e1", "a", "b"),
                make_edge("e2", "a", "b", target_port="in2"),
            ),
        )
        self.assertEqual(compile_document(document).workflow.dependencies["b"], ("a",))

    def test_compile_reverse_document_order(self):
        document = make_doc(
            (make_node("c", x=200), make_node("b", x=100), make_node("a")),
            (make_edge("e1", "a", "b"), make_edge("e2", "b", "c")),
        )
        self.assertEqual(compile_document(document).workflow.order, ("a", "b", "c"))

    def test_compile_single_node_entries_and_exits(self):
        result = compile_document(make_doc([make_node("a")]))
        self.assertEqual(result.workflow.entry_nodes, ("a",))
        self.assertEqual(result.workflow.exit_nodes, ("a",))

    def test_compile_dependencies_include_active_keys_only(self):
        workflow = compile_document(chain_doc("a", "b", "c")).workflow
        self.assertEqual(set(workflow.dependencies), {"a", "b", "c"})

    def test_compile_no_transitive_dependencies(self):
        workflow = compile_document(chain_doc("a", "b", "c", "d")).workflow
        self.assertEqual(workflow.dependencies["d"], ("c",))

    def test_compile_success_diagnostics_is_tuple(self):
        result = compile_document(chain_doc("a", "b"))
        self.assertIsInstance(result.diagnostics, tuple)

    def test_compile_failure_diagnostics_is_tuple(self):
        result = compile_document(chain_doc("a", "b", disabled=("a",)))
        self.assertIsInstance(result.diagnostics, tuple)


class DisabledPolicyTests(unittest.TestCase):
    def test_default_policy_skips_disabled_node(self):
        result = compile_document(chain_doc("a", "d", "b", disabled=("d",)))
        self.assertTrue(result.ok)
        self.assertNotIn("d", result.workflow.order)

    def test_skip_removes_disabled_node(self):
        result = compile_document(
            chain_doc("a", "d", "b", disabled=("d",)),
            disabled_policy="skip",
        )
        self.assertNotIn("d", result.workflow.order)

    def test_skip_removes_incident_edges_without_bridging(self):
        result = compile_document(
            chain_doc("a", "d", "b", disabled=("d",)),
            disabled_policy="skip",
        )
        self.assertEqual(result.workflow.dependencies["b"], ())
        self.assertEqual(result.workflow.order, ("a", "b"))

    def test_skip_dependencies_exclude_disabled_source(self):
        result = compile_document(
            chain_doc("d", "b", disabled=("d",)),
            disabled_policy="skip",
        )
        self.assertEqual(result.workflow.dependencies, {"b": ()})

    def test_skip_entries_and_exits_without_bridge(self):
        result = compile_document(
            chain_doc("a", "d", "b", disabled=("d",)),
            disabled_policy="skip",
        )
        self.assertEqual(result.workflow.entry_nodes, ("a", "b"))
        self.assertEqual(result.workflow.exit_nodes, ("a", "b"))

    def test_skip_order_excludes_disabled_node(self):
        result = compile_document(
            chain_doc("a", "d", "b", disabled=("d",)),
            disabled_policy="skip",
        )
        self.assertEqual(result.workflow.order, ("a", "b"))

    def test_skip_configs_exclude_disabled_node(self):
        result = compile_document(
            chain_doc("a", "d", "b", disabled=("d",)),
            disabled_policy="skip",
        )
        self.assertNotIn("d", result.workflow.node_configs)

    def test_skip_only_disabled_nodes_compiles_empty_workflow(self):
        result = compile_document(
            make_doc([make_node("a", disabled=True)]),
            disabled_policy="skip",
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.workflow.order, ())
        self.assertEqual(result.workflow.entry_nodes, ())
        self.assertEqual(result.workflow.exit_nodes, ())

    def test_disabled_error_policy_fails(self):
        result = compile_document(
            chain_doc("a", "d", "b", disabled=("d",)),
            disabled_policy="error",
        )
        self.assertFalse(result.ok)

    def test_disabled_error_policy_has_no_workflow(self):
        result = compile_document(
            chain_doc("a", "d", "b", disabled=("d",)),
            disabled_policy="error",
        )
        self.assertIsNone(result.workflow)

    def test_disabled_error_policy_emits_error_diagnostic(self):
        result = compile_document(
            chain_doc("a", "d", "b", disabled=("d",)),
            disabled_policy="error",
        )
        errors = [diagnostic for diagnostic in result.diagnostics if diagnostic.severity == "error"]
        self.assertEqual([diagnostic.code for diagnostic in errors], ["DISABLED_NODE"])

    def test_disabled_error_policy_reports_each_disabled_node(self):
        nodes = (
            make_node("a", disabled=True),
            make_node("b", disabled=True, x=100),
        )
        result = compile_document(make_doc(nodes), disabled_policy="error")
        errors = [
            diagnostic
            for diagnostic in result.diagnostics
            if diagnostic.code == "DISABLED_NODE"
        ]
        self.assertEqual([diagnostic.node_id for diagnostic in errors], ["a", "b"])

    def test_disabled_error_diagnostics_are_sorted(self):
        nodes = (
            make_node("a", disabled=True),
            make_node("b", disabled=True, x=100),
        )
        result = compile_document(make_doc(nodes), disabled_policy="error")
        severities = [diagnostic.severity for diagnostic in result.diagnostics]
        self.assertEqual(severities, ["error", "error", "warning", "warning", "warning", "warning"])

    def test_disabled_error_preserves_lint_info(self):
        result = compile_document(
            chain_doc("a", "d", "b", disabled=("d",)),
            disabled_policy="error",
        )
        self.assertIn("DISABLED_NODE_CONNECTED", codes(result.diagnostics))

    def test_disabled_include_policy_succeeds(self):
        result = compile_document(
            chain_doc("a", "d", "b", disabled=("d",)),
            disabled_policy="include",
        )
        self.assertTrue(result.ok)

    def test_disabled_include_keeps_node_in_order(self):
        result = compile_document(
            chain_doc("a", "d", "b", disabled=("d",)),
            disabled_policy="include",
        )
        self.assertEqual(result.workflow.order, ("a", "d", "b"))

    def test_disabled_include_keeps_dependencies(self):
        result = compile_document(
            chain_doc("a", "d", "b", disabled=("d",)),
            disabled_policy="include",
        )
        self.assertEqual(result.workflow.dependencies["d"], ("a",))
        self.assertEqual(result.workflow.dependencies["b"], ("d",))

    def test_disabled_include_keeps_configs(self):
        nodes = (
            make_node("a", config={"v": 1}),
            make_node("d", disabled=True, x=100, config={"v": 2}),
        )
        result = compile_document(
            make_doc(nodes, (make_edge("e1", "a", "d"),)),
            disabled_policy="include",
        )
        self.assertEqual(result.workflow.node_configs["d"], {"v": 2})

    def test_disabled_include_entries_and_exits(self):
        result = compile_document(
            chain_doc("a", "d", "b", disabled=("d",)),
            disabled_policy="include",
        )
        self.assertEqual(result.workflow.entry_nodes, ("a",))
        self.assertEqual(result.workflow.exit_nodes, ("b",))

    def test_invalid_disabled_policy_raises(self):
        with self.assertRaises(ValueError):
            compile_document(chain_doc("a", "b"), disabled_policy="unknown")


class CompileFailureTests(unittest.TestCase):
    def test_compile_empty_document_fails(self):
        result = compile_document(make_doc())
        self.assertFalse(result.ok)
        self.assertIn("EMPTY_DOCUMENT", codes(result.diagnostics))

    def test_compile_cycle_fails(self):
        document = make_doc(
            chain_nodes("a", "b"),
            (make_edge("e1", "a", "b"), make_edge("e2", "b", "a")),
        )
        result = compile_document(document)
        self.assertFalse(result.ok)
        self.assertIn("CYCLE_DETECTED", codes(result.diagnostics))

    def test_compile_cycle_has_no_workflow(self):
        document = make_doc(
            chain_nodes("a", "b"),
            (make_edge("e1", "a", "b"), make_edge("e2", "b", "a")),
        )
        self.assertIsNone(compile_document(document).workflow)

    def test_compile_warning_only_document_succeeds(self):
        nodes = (
            make_node("a", label="Same"),
            make_node("b", label="Same", x=100),
        )
        result = compile_document(make_doc(nodes, (make_edge("e1", "a", "b"),)))
        self.assertTrue(result.ok)
        self.assertIn("DUPLICATE_LABEL", codes(result.diagnostics))

    def test_compile_isolated_node_succeeds(self):
        result = compile_document(make_doc([make_node("a")]))
        self.assertTrue(result.ok)
        self.assertEqual(result.workflow.order, ("a",))

    def test_compile_overlap_warning_succeeds(self):
        nodes = (make_node("a", x=0), make_node("b", x=5))
        result = compile_document(make_doc(nodes, (make_edge("e1", "a", "b"),)))
        self.assertTrue(result.ok)
        self.assertIn("NODE_OVERLAP", codes(result.diagnostics))

    def test_compile_lint_error_precedes_disabled_error(self):
        nodes = (
            make_node("a"),
            make_node("b", x=100),
            make_node("d", x=200, disabled=True),
        )
        document = make_doc(
            nodes,
            (
                make_edge("e1", "a", "b"),
                make_edge("e2", "b", "a"),
                make_edge("e3", "d", "a"),
            ),
        )
        result = compile_document(document, disabled_policy="error")
        self.assertNotIn("DISABLED_NODE", codes(result.diagnostics))


class CompileSerializationTests(unittest.TestCase):
    def test_compiled_workflow_to_dict_keys(self):
        workflow = compile_document(chain_doc("a", "b")).workflow
        self.assertEqual(
            set(workflow.to_dict()),
            {
                "document_id",
                "document_version",
                "order",
                "dependencies",
                "node_configs",
                "entry_nodes",
                "exit_nodes",
                "source_hash",
            },
        )

    def test_compiled_workflow_to_dict_order_is_list(self):
        workflow = compile_document(chain_doc("a", "b")).workflow
        self.assertEqual(workflow.to_dict()["order"], ["a", "b"])

    def test_compiled_workflow_to_dict_dependencies_are_lists(self):
        workflow = compile_document(chain_doc("a", "b")).workflow
        self.assertEqual(workflow.to_dict()["dependencies"], {"a": [], "b": ["a"]})

    def test_compiled_workflow_to_dict_configs_are_plain(self):
        nodes = (
            make_node("a", config={"items": [1, 2], "nested": {"ok": True}}),
            make_node("b", x=100),
        )
        workflow = compile_document(
            make_doc(nodes, (make_edge("e1", "a", "b"),))
        ).workflow
        self.assertEqual(
            workflow.to_dict()["node_configs"]["a"],
            {"items": [1, 2], "nested": {"ok": True}},
        )

    def test_compile_result_to_dict_success(self):
        result = compile_document(chain_doc("a", "b"))
        payload = result.to_dict()
        self.assertTrue(payload["ok"])
        self.assertIsInstance(payload["workflow"], dict)

    def test_compile_result_to_dict_failure(self):
        result = compile_document(make_doc())
        payload = result.to_dict()
        self.assertFalse(payload["ok"])
        self.assertIsNone(payload["workflow"])

    def test_compile_result_to_dict_diagnostics(self):
        result = compile_document(make_doc())
        self.assertEqual(
            result.to_dict()["diagnostics"],
            [diagnostic.to_dict() for diagnostic in result.diagnostics],
        )

    def test_compiled_workflow_is_dataclass_instance(self):
        workflow = compile_document(chain_doc("a", "b")).workflow
        self.assertIsInstance(workflow, CompiledWorkflow)

    def test_compile_result_is_dataclass_instance(self):
        self.assertIsInstance(compile_document(chain_doc("a", "b")), CompileResult)

    def test_compile_result_diagnostics_are_diagnostic_instances(self):
        result = compile_document(make_doc())
        self.assertIsInstance(result.diagnostics[0], Diagnostic)

    def test_compiled_workflow_to_dict_preserves_identity(self):
        workflow = compile_document(
            chain_doc("a", "b", doc_id="doc-9", version=3)
        ).workflow
        payload = workflow.to_dict()
        self.assertEqual(payload["document_id"], "doc-9")
        self.assertEqual(payload["document_version"], 3)

    def test_compile_result_to_dict_entries_and_exits(self):
        payload = compile_document(chain_doc("a", "b")).workflow.to_dict()
        self.assertEqual(payload["entry_nodes"], ["a"])
        self.assertEqual(payload["exit_nodes"], ["b"])


if __name__ == "__main__":
    unittest.main()

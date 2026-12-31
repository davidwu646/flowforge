import unittest

from flowforge.editor import (
    Diagnostic,
    EditorDocument,
    EditorEdge,
    EditorNode,
    EditorPort,
    Point,
    Size,
    has_errors,
    lint,
)


def make_node(
    node_id,
    *,
    x=0.0,
    y=0.0,
    label="",
    disabled=False,
    width=10.0,
    height=10.0,
):
    return EditorNode(
        id=node_id,
        type="task",
        label=label,
        disabled=disabled,
        position=Point(x, y),
        size=Size(width, height),
        inputs=(EditorPort(id="in"),),
        outputs=(EditorPort(id="out"),),
    )


def make_edge(edge_id, source, target):
    return EditorEdge(id=edge_id, source=source, target=target)


def make_doc(nodes=(), edges=()):
    return EditorDocument(id="doc", nodes=tuple(nodes), edges=tuple(edges))


def chain_nodes(*node_ids):
    return tuple(
        make_node(node_id, x=index * 100.0)
        for index, node_id in enumerate(node_ids)
    )


def by_code(diagnostics, code):
    return [diagnostic for diagnostic in diagnostics if diagnostic.code == code]


class DiagnosticModelTests(unittest.TestCase):
    def test_diagnostic_field_defaults(self):
        diagnostic = Diagnostic("SAMPLE", "warning", "Sample warning")
        self.assertIsNone(diagnostic.node_id)
        self.assertIsNone(diagnostic.edge_id)
        self.assertIsNone(diagnostic.suggestion)

    def test_diagnostic_explicit_fields(self):
        diagnostic = Diagnostic(
            "SAMPLE",
            "info",
            "Message",
            node_id="a",
            edge_id="e1",
            suggestion="Fix it",
        )
        self.assertEqual(diagnostic.node_id, "a")
        self.assertEqual(diagnostic.edge_id, "e1")
        self.assertEqual(diagnostic.suggestion, "Fix it")

    def test_diagnostic_to_dict(self):
        diagnostic = Diagnostic("SAMPLE", "error", "Broken", node_id="a")
        self.assertEqual(
            diagnostic.to_dict(),
            {
                "code": "SAMPLE",
                "severity": "error",
                "message": "Broken",
                "node_id": "a",
                "edge_id": None,
                "suggestion": None,
            },
        )

    def test_diagnostic_rejects_invalid_severity(self):
        with self.assertRaises(ValueError):
            Diagnostic("SAMPLE", "fatal", "Invalid")

    def test_has_errors_returns_true_for_error(self):
        self.assertTrue(has_errors((Diagnostic("X", "error", "Broken"),)))

    def test_has_errors_returns_false_for_warnings_and_info(self):
        diagnostics = (
            Diagnostic("W", "warning", "Warning"),
            Diagnostic("I", "info", "Info"),
        )
        self.assertFalse(has_errors(diagnostics))

    def test_has_errors_returns_false_for_empty_input(self):
        self.assertFalse(has_errors(()))


class LintRuleTests(unittest.TestCase):
    def test_empty_document_emits_one_error(self):
        diagnostics = lint(make_doc())
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0].code, "EMPTY_DOCUMENT")
        self.assertEqual(diagnostics[0].severity, "error")

    def test_empty_document_has_suggestion(self):
        diagnostic = lint(make_doc())[0]
        self.assertTrue(diagnostic.suggestion)

    def test_simple_chain_has_no_errors(self):
        document = make_doc(chain_nodes("a", "b"), (make_edge("e1", "a", "b"),))
        self.assertFalse(has_errors(lint(document)))

    def test_chain_entry_is_not_unreachable(self):
        document = make_doc(chain_nodes("a", "b"), (make_edge("e1", "a", "b"),))
        self.assertEqual(by_code(lint(document), "UNREACHABLE_NODE"), [])

    def test_chain_terminal_is_dead_end(self):
        document = make_doc(chain_nodes("a", "b"), (make_edge("e1", "a", "b"),))
        dead_ends = by_code(lint(document), "DEAD_END_NODE")
        self.assertEqual([diagnostic.node_id for diagnostic in dead_ends], ["b"])

    def test_chain_non_terminal_is_not_dead_end(self):
        document = make_doc(chain_nodes("a", "b"), (make_edge("e1", "a", "b"),))
        dead_ends = by_code(lint(document), "DEAD_END_NODE")
        self.assertNotIn("a", [diagnostic.node_id for diagnostic in dead_ends])

    def test_isolated_node_emits_warning(self):
        diagnostics = by_code(lint(make_doc([make_node("a")])), "ISOLATED_NODE")
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0].node_id, "a")
        self.assertEqual(diagnostics[0].severity, "warning")

    def test_isolated_node_is_also_dead_end(self):
        diagnostics = by_code(lint(make_doc([make_node("a")])), "DEAD_END_NODE")
        self.assertEqual([diagnostic.node_id for diagnostic in diagnostics], ["a"])

    def test_isolated_node_is_not_unreachable(self):
        diagnostics = by_code(lint(make_doc([make_node("a")])), "UNREACHABLE_NODE")
        self.assertEqual(diagnostics, [])

    def test_duplicate_label_emits_warning(self):
        nodes = (make_node("a", label="Shared"), make_node("b", label="Shared", x=100))
        diagnostics = by_code(lint(make_doc(nodes)), "DUPLICATE_LABEL")
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0].severity, "warning")
        self.assertEqual(diagnostics[0].node_id, "a")

    def test_duplicate_label_message_lists_all_nodes(self):
        nodes = (
            make_node("b", label="Shared", x=100),
            make_node("a", label="Shared"),
            make_node("c", label="Shared", x=200),
        )
        diagnostic = by_code(lint(make_doc(nodes)), "DUPLICATE_LABEL")[0]
        self.assertIn("a, b, c", diagnostic.message)

    def test_blank_labels_are_not_duplicates(self):
        nodes = (make_node("a", x=0), make_node("b", x=100))
        self.assertEqual(by_code(lint(make_doc(nodes)), "DUPLICATE_LABEL"), [])

    def test_unique_labels_are_not_duplicates(self):
        nodes = (make_node("a", label="A"), make_node("b", label="B", x=100))
        self.assertEqual(by_code(lint(make_doc(nodes)), "DUPLICATE_LABEL"), [])

    def test_three_duplicate_nodes_emit_one_diagnostic(self):
        nodes = tuple(
            make_node(node_id, label="Same", x=index * 100)
            for index, node_id in enumerate(("a", "b", "c"))
        )
        diagnostics = by_code(lint(make_doc(nodes)), "DUPLICATE_LABEL")
        self.assertEqual(len(diagnostics), 1)

    def test_two_node_cycle_reports_path(self):
        document = make_doc(
            chain_nodes("a", "b"),
            (make_edge("e1", "a", "b"), make_edge("e2", "b", "a")),
        )
        cycle = by_code(lint(document), "CYCLE_DETECTED")[0]
        self.assertEqual(cycle.severity, "error")
        self.assertIn("a -> b -> a", cycle.message)

    def test_cycle_has_suggestion(self):
        document = make_doc(
            chain_nodes("a", "b"),
            (make_edge("e1", "a", "b"), make_edge("e2", "b", "a")),
        )
        self.assertTrue(by_code(lint(document), "CYCLE_DETECTED")[0].suggestion)

    def test_three_node_cycle_uses_canonical_path(self):
        document = make_doc(
            chain_nodes("c", "b", "a"),
            (
                make_edge("e1", "b", "c"),
                make_edge("e2", "c", "a"),
                make_edge("e3", "a", "b"),
            ),
        )
        cycle = by_code(lint(document), "CYCLE_DETECTED")[0]
        self.assertIn("a -> b -> c -> a", cycle.message)

    def test_two_disjoint_cycles_are_both_reported(self):
        document = make_doc(
            chain_nodes("a", "b", "c", "d"),
            (
                make_edge("e1", "a", "b"),
                make_edge("e2", "b", "a"),
                make_edge("e3", "c", "d"),
                make_edge("e4", "d", "c"),
            ),
        )
        self.assertEqual(len(by_code(lint(document), "CYCLE_DETECTED")), 2)

    def test_cycle_only_component_is_unreachable(self):
        document = make_doc(
            chain_nodes("a", "b"),
            (make_edge("e1", "a", "b"), make_edge("e2", "b", "a")),
        )
        unreachable = by_code(lint(document), "UNREACHABLE_NODE")
        self.assertEqual([diagnostic.node_id for diagnostic in unreachable], ["a", "b"])

    def test_disabled_connected_node_emits_info(self):
        document = make_doc(
            (make_node("a"), make_node("d", disabled=True, x=100)),
            (make_edge("e1", "a", "d"),),
        )
        diagnostics = by_code(lint(document), "DISABLED_NODE_CONNECTED")
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0].severity, "info")
        self.assertEqual(diagnostics[0].node_id, "d")

    def test_disabled_connected_message_counts_edges(self):
        document = make_doc(
            (make_node("a"), make_node("d", disabled=True, x=100), make_node("b", x=200)),
            (make_edge("e1", "a", "d"), make_edge("e2", "d", "b")),
        )
        diagnostic = by_code(lint(document), "DISABLED_NODE_CONNECTED")[0]
        self.assertIn("2 connection(s)", diagnostic.message)

    def test_disabled_isolated_node_has_no_connected_info(self):
        diagnostics = by_code(lint(make_doc([make_node("d", disabled=True)])), "DISABLED_NODE_CONNECTED")
        self.assertEqual(diagnostics, [])

    def test_overlapping_nodes_emit_warning(self):
        document = make_doc((make_node("a", x=0), make_node("b", x=5)))
        diagnostics = by_code(lint(document), "NODE_OVERLAP")
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0].severity, "warning")

    def test_overlap_message_names_both_nodes(self):
        document = make_doc((make_node("a", x=0), make_node("b", x=5)))
        message = by_code(lint(document), "NODE_OVERLAP")[0].message
        self.assertIn("'a'", message)
        self.assertIn("'b'", message)

    def test_touching_nodes_do_not_overlap(self):
        document = make_doc((make_node("a", x=0), make_node("b", x=10)))
        self.assertEqual(by_code(lint(document), "NODE_OVERLAP"), [])

    def test_separated_nodes_do_not_overlap(self):
        document = make_doc((make_node("a", x=0), make_node("b", x=100)))
        self.assertEqual(by_code(lint(document), "NODE_OVERLAP"), [])

    def test_vertically_overlapping_nodes_warn(self):
        document = make_doc((make_node("a", x=0, y=0), make_node("b", x=0, y=5)))
        self.assertEqual(len(by_code(lint(document), "NODE_OVERLAP")), 1)

    def test_three_overlapping_nodes_emit_three_pairs(self):
        nodes = (
            make_node("a", x=0),
            make_node("b", x=1),
            make_node("c", x=2),
        )
        self.assertEqual(len(by_code(lint(make_doc(nodes)), "NODE_OVERLAP")), 3)

    def test_overlap_node_id_uses_sorted_id(self):
        nodes = (make_node("b", x=0), make_node("a", x=5))
        diagnostic = by_code(lint(make_doc(nodes)), "NODE_OVERLAP")[0]
        self.assertEqual(diagnostic.node_id, "a")

    def test_diamond_graph_has_no_unreachable_nodes(self):
        document = make_doc(
            chain_nodes("a", "b", "c", "d"),
            (
                make_edge("e1", "a", "b"),
                make_edge("e2", "a", "c"),
                make_edge("e3", "b", "d"),
                make_edge("e4", "c", "d"),
            ),
        )
        self.assertEqual(by_code(lint(document), "UNREACHABLE_NODE"), [])

    def test_disconnected_sources_are_both_reachable(self):
        document = make_doc(
            chain_nodes("a", "b", "c", "d"),
            (make_edge("e1", "a", "b"), make_edge("e2", "c", "d")),
        )
        self.assertEqual(by_code(lint(document), "UNREACHABLE_NODE"), [])

    def test_cycle_with_entry_has_no_unreachable_nodes(self):
        document = make_doc(
            chain_nodes("a", "b", "c"),
            (
                make_edge("e1", "a", "b"),
                make_edge("e2", "b", "c"),
                make_edge("e3", "c", "b"),
            ),
        )
        self.assertEqual(by_code(lint(document), "UNREACHABLE_NODE"), [])


class LintOrderingTests(unittest.TestCase):
    def test_severity_order_errors_warnings_info(self):
        document = make_doc(
            chain_nodes("a", "b", "z", "y"),
            (
                make_edge("e1", "a", "b"),
                make_edge("e2", "b", "a"),
                make_edge("e3", "z", "a"),
            ),
        )
        nodes = tuple(
            make_node(node.id, x=node.position.x, disabled=node.id == "z")
            for node in document.nodes
        )
        document = make_doc(nodes, document.edges)
        diagnostics = lint(document)
        self.assertEqual(
            [diagnostic.severity for diagnostic in diagnostics],
            ["error", "warning", "warning", "info"],
        )

    def test_same_severity_sorted_by_code(self):
        nodes = (
            make_node("a", label="Same", x=0),
            make_node("b", label="Same", x=100),
        )
        diagnostics = lint(make_doc(nodes))
        self.assertEqual(
            [diagnostic.code for diagnostic in diagnostics],
            [
                "DEAD_END_NODE",
                "DEAD_END_NODE",
                "DUPLICATE_LABEL",
                "ISOLATED_NODE",
                "ISOLATED_NODE",
            ],
        )

    def test_same_code_sorted_by_node_id(self):
        nodes = (make_node("b", x=100), make_node("a", x=0))
        diagnostics = by_code(lint(make_doc(nodes)), "DEAD_END_NODE")
        self.assertEqual([diagnostic.node_id for diagnostic in diagnostics], ["a", "b"])

    def test_repeated_lint_is_stable(self):
        document = make_doc(
            chain_nodes("b", "a"),
            (make_edge("e1", "a", "b"),),
        )
        self.assertEqual(lint(document), lint(document))

    def test_lint_returns_tuple(self):
        self.assertIsInstance(lint(make_doc()), tuple)

    def test_all_rule_diagnostics_include_suggestions(self):
        documents = [
            make_doc(),
            make_doc(
                chain_nodes("a", "b"),
                (make_edge("e1", "a", "b"), make_edge("e2", "b", "a")),
            ),
            make_doc(
                (make_node("a", label="X"), make_node("b", label="X", x=1)),
            ),
            make_doc(
                (make_node("a"), make_node("d", disabled=True, x=5)),
                (make_edge("e1", "a", "d"),),
            ),
        ]
        diagnostics = [diagnostic for document in documents for diagnostic in lint(document)]
        self.assertTrue(all(diagnostic.suggestion for diagnostic in diagnostics))


if __name__ == "__main__":
    unittest.main()

"""Tests for editor undo/redo history and transactions."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from flowforge.editor import (
    AddNode,
    CompositeOperation,
    EditorDocument,
    EditorHistory,
    EditorNode,
    EditorOperationError,
    HistoryEntry,
    MoveNodes,
    Point,
    RemoveNode,
    RenameNode,
    Transaction,
)

CREATED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
UPDATED = datetime(2026, 1, 2, 4, 5, 6, tzinfo=timezone.utc)
TICK = datetime(2026, 1, 3, 0, 0, 0, tzinfo=timezone.utc)


def make_node(node_id: str = "a", **overrides: Any) -> EditorNode:
    values: dict[str, Any] = {
        "type": "action",
        "label": node_id,
        "position": Point(0, 0),
        "config": {"enabled": True},
        "inputs": ("in",),
        "outputs": ("out",),
    }
    values.update(overrides)
    return EditorNode(id=node_id, **values)


def make_document(**overrides: Any) -> EditorDocument:
    values: dict[str, Any] = {
        "id": "doc",
        "name": "History",
        "version": 1,
        "nodes": (make_node("a"), make_node("b", position=Point(100, 0))),
        "viewport": {"pan": {"x": 1, "y": 2}, "zoom": 1.5, "width": 800, "height": 600},
        "metadata": {"author": "FlowForge"},
        "created": CREATED,
        "updated": UPDATED,
    }
    values.update(overrides)
    return EditorDocument(**values)


def graph_state(document: EditorDocument) -> tuple[Any, ...]:
    return (
        document.name,
        document.nodes,
        document.edges,
        document.groups,
        document.viewport,
        dict(document.metadata),
        document.created,
    )


class SteppingClock:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> datetime:
        self.calls += 1
        return TICK + timedelta(seconds=self.calls)


class HistoryTestCase(unittest.TestCase):
    def assert_operation_error(self, callable_: Callable[[], Any], operation: str | None = None) -> EditorOperationError:
        with self.assertRaises(EditorOperationError) as caught:
            callable_()
        if operation is not None:
            self.assertEqual(caught.exception.operation, operation)
        return caught.exception


class HistoryEntryTests(HistoryTestCase):
    def test_defaults_aliases_and_to_dict(self) -> None:
        before = make_document()
        after = before.with_node(make_node("a", label="Renamed"))
        entry = HistoryEntry(RenameNode("a", "Renamed"), before, after, TICK)
        self.assertEqual(entry.sequence, 0)
        self.assertEqual(entry.description, "Rename node a to 'Renamed'")
        self.assertEqual(entry.command, entry.operation)
        payload = entry.to_dict()
        self.assertEqual(
            set(payload),
            {"sequence", "description", "operation", "timestamp", "before_version", "after_version"},
        )
        self.assertEqual(payload["sequence"], 0)
        self.assertEqual(payload["operation"]["type"], "rename_node")
        self.assertEqual(payload["timestamp"], "2026-01-03T00:00:00Z")
        self.assertEqual(payload["before_version"], before.version)
        self.assertEqual(payload["after_version"], after.version)
        self.assertNotIn("before", payload)
        self.assertNotIn("after", payload)

    def test_sequence_and_timestamp_normalization(self) -> None:
        document = make_document()
        entry = HistoryEntry(RemoveNode("a"), document, document, "2026-01-03T01:02:03+02:00", sequence=4)
        self.assertEqual(entry.sequence, 4)
        self.assertEqual(entry.timestamp, datetime(2026, 1, 2, 23, 2, 3, tzinfo=timezone.utc))
        self.assertEqual(entry.to_dict()["timestamp"], "2026-01-02T23:02:03Z")

    def test_rejects_invalid_operation_and_documents(self) -> None:
        document = make_document()
        self.assert_operation_error(lambda: HistoryEntry("bad", document, document, TICK))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: HistoryEntry(RemoveNode("a"), None, document, TICK))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: HistoryEntry(RemoveNode("a"), document, {}, TICK))  # type: ignore[arg-type]

    def test_rejects_invalid_timestamp_and_sequence(self) -> None:
        document = make_document()
        for timestamp in ("", "not-a-time", None, 1):
            with self.subTest(timestamp=timestamp):
                self.assert_operation_error(lambda timestamp=timestamp: HistoryEntry(RemoveNode("a"), document, document, timestamp))  # type: ignore[arg-type]
        for sequence in (-1, True, "1", 1.5):
            with self.subTest(sequence=sequence):
                self.assert_operation_error(lambda sequence=sequence: HistoryEntry(RemoveNode("a"), document, document, TICK, sequence=sequence))  # type: ignore[arg-type]


class EditorHistoryCoreTests(HistoryTestCase):
    def test_initial_properties_and_aliases(self) -> None:
        document = make_document()
        history = EditorHistory(document)
        self.assertIs(history.document, document)
        self.assertIs(history.current, document)
        self.assertIs(history.current_document, document)
        self.assertEqual(history.capacity, 100)
        self.assertEqual(history.max_entries, 100)
        self.assertFalse(history.coalesce_moves)
        self.assertEqual(history.undo_stack, ())
        self.assertEqual(history.redo_stack, ())
        self.assertEqual(history.history, ())
        self.assertFalse(history.can_undo())
        self.assertFalse(history.can_redo())

    def test_capacity_aliases_and_override_order(self) -> None:
        document = make_document()
        self.assertEqual(EditorHistory(document, capacity=7).capacity, 7)
        self.assertEqual(EditorHistory(document, max_entries=5).capacity, 5)
        self.assertEqual(EditorHistory(document, max_size=3).capacity, 3)
        self.assertEqual(EditorHistory(document, capacity=7, max_entries=5, max_size=3).capacity, 3)

    def test_invalid_constructor_arguments(self) -> None:
        document = make_document()
        self.assert_operation_error(lambda: EditorHistory(None))  # type: ignore[arg-type]
        for capacity in (0, -1, True, "1", 1.5):
            with self.subTest(capacity=capacity):
                self.assert_operation_error(lambda capacity=capacity: EditorHistory(document, capacity=capacity))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: EditorHistory(document, coalesce_moves=1))  # type: ignore[arg-type]
        self.assert_operation_error(lambda: EditorHistory(document, clock=3))  # type: ignore[arg-type]

    def test_execute_applies_operation_and_records_entry(self) -> None:
        document = make_document()
        history = EditorHistory(document, clock=lambda: TICK)
        updated = history.execute(RenameNode("a", "Renamed"))
        self.assertIs(history.document, updated)
        self.assertEqual(updated.nodes[0].label, "Renamed")
        self.assertEqual(document.nodes[0].label, "a")
        self.assertEqual(len(history.undo_stack), 1)
        entry = history.undo_stack[0]
        self.assertEqual(entry.sequence, 1)
        self.assertEqual(entry.operation, RenameNode("a", "Renamed"))
        self.assertIs(entry.before, document)
        self.assertIs(entry.after, updated)
        self.assertEqual(entry.timestamp, TICK)
        self.assertTrue(history.can_undo())
        self.assertFalse(history.can_redo())

    def test_execute_assigns_increasing_sequences(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        history.execute(RenameNode("a", "1"))
        history.execute(RenameNode("a", "2"))
        history.execute(RenameNode("a", "3"))
        self.assertEqual(tuple(entry.sequence for entry in history.undo_stack), (1, 2, 3))

    def test_execute_rejects_non_operation(self) -> None:
        history = EditorHistory(make_document())
        self.assert_operation_error(lambda: history.execute("bad"), "execute")  # type: ignore[arg-type]
        self.assertEqual(history.undo_stack, ())

    def test_failed_operation_does_not_record_or_change_document(self) -> None:
        document = make_document()
        history = EditorHistory(document)
        self.assert_operation_error(lambda: history.execute(RemoveNode("missing")))
        self.assertIs(history.document, document)
        self.assertEqual(history.undo_stack, ())
        self.assertEqual(history.redo_stack, ())

    def test_invalid_clock_result_does_not_record(self) -> None:
        document = make_document()
        history = EditorHistory(document, clock=lambda: "not-a-time")  # type: ignore[arg-type]
        self.assert_operation_error(lambda: history.execute(RenameNode("a", "X")), "execute")
        self.assertIs(history.document, document)
        self.assertEqual(history.undo_stack, ())

    def test_undo_restores_previous_content_and_moves_entry_to_redo(self) -> None:
        document = make_document()
        history = EditorHistory(document, clock=lambda: TICK)
        history.execute(RenameNode("a", "Renamed"))
        restored = history.undo()
        self.assertEqual(graph_state(restored), graph_state(document))
        self.assertEqual(history.undo_stack, ())
        self.assertEqual(len(history.redo_stack), 1)
        self.assertEqual(history.redo_stack[0].operation, RenameNode("a", "Renamed"))
        self.assertTrue(history.can_redo())

    def test_redo_reapplies_operation_and_moves_entry_back(self) -> None:
        document = make_document()
        history = EditorHistory(document, clock=lambda: TICK)
        history.execute(RenameNode("a", "Renamed"))
        history.undo()
        redone = history.redo()
        self.assertEqual(redone.nodes[0].label, "Renamed")
        self.assertEqual(len(history.undo_stack), 1)
        self.assertEqual(history.redo_stack, ())

    def test_undo_and_redo_empty_history_raise(self) -> None:
        history = EditorHistory(make_document())
        self.assert_operation_error(lambda: history.undo(), "undo")
        self.assert_operation_error(lambda: history.redo(), "redo")

    def test_multiple_undo_and_redo_walk_full_stack(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        history.execute(RenameNode("a", "1"))
        history.execute(RenameNode("a", "2"))
        history.execute(RenameNode("a", "3"))
        self.assertEqual(history.undo().nodes[0].label, "2")
        self.assertEqual(history.undo().nodes[0].label, "1")
        self.assertEqual(history.undo().nodes[0].label, "a")
        self.assertEqual(history.redo().nodes[0].label, "1")
        self.assertEqual(history.redo().nodes[0].label, "2")
        self.assertEqual(history.redo().nodes[0].label, "3")
        self.assertEqual(len(history.undo_stack), 3)
        self.assertEqual(history.redo_stack, ())

    def test_execute_after_undo_clears_redo(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        history.execute(RenameNode("a", "1"))
        history.execute(RenameNode("a", "2"))
        history.undo()
        self.assertTrue(history.can_redo())
        history.execute(RenameNode("a", "replacement"))
        self.assertFalse(history.can_redo())
        self.assertEqual(history.redo_stack, ())
        self.assertEqual(tuple(entry.sequence for entry in history.undo_stack), (1, 3))

    def test_clear_discards_history_and_restarts_sequences(self) -> None:
        document = make_document()
        history = EditorHistory(document, clock=lambda: TICK)
        history.execute(RenameNode("a", "1"))
        history.execute(RenameNode("a", "2"))
        history.undo()
        current = history.document
        history.clear()
        self.assertIs(history.document, current)
        self.assertEqual(history.undo_stack, ())
        self.assertEqual(history.redo_stack, ())
        history.execute(RenameNode("a", "new"))
        self.assertEqual(history.undo_stack[0].sequence, 1)


class HistoryCapacityAndJumpTests(HistoryTestCase):
    def test_capacity_evicts_oldest_entries(self) -> None:
        history = EditorHistory(make_document(), capacity=2, clock=lambda: TICK)
        for label in ("1", "2", "3", "4"):
            history.execute(RenameNode("a", label))
        self.assertEqual(len(history.undo_stack), 2)
        self.assertEqual(tuple(entry.operation.label for entry in history.undo_stack), ("3", "4"))
        self.assertEqual(tuple(entry.sequence for entry in history.undo_stack), (3, 4))

    def test_max_entries_and_max_size_aliases_limit_history(self) -> None:
        history = EditorHistory(make_document(), max_entries=2, clock=lambda: TICK)
        for label in ("1", "2", "3"):
            history.execute(RenameNode("a", label))
        self.assertEqual(len(history.undo_stack), 2)
        other = EditorHistory(make_document(), max_size=1, clock=lambda: TICK)
        other.execute(RenameNode("a", "1"))
        other.execute(RenameNode("a", "2"))
        self.assertEqual(len(other.undo_stack), 1)

    def test_jump_to_initial_middle_and_latest(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        history.execute(RenameNode("a", "1"))
        history.execute(RenameNode("a", "2"))
        history.execute(RenameNode("a", "3"))
        self.assertEqual(history.jump_to(0).nodes[0].label, "a")
        self.assertEqual(len(history.redo_stack), 3)
        self.assertEqual(history.jump_to(2).nodes[0].label, "2")
        self.assertEqual(len(history.undo_stack), 2)
        self.assertEqual(len(history.redo_stack), 1)
        self.assertEqual(history.jump_to(3).nodes[0].label, "3")
        self.assertEqual(history.jump_to(3).nodes[0].label, "3")

    def test_jump_to_returns_current_when_index_matches(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        history.execute(RenameNode("a", "1"))
        current = history.document
        self.assertIs(history.jump_to(1), current)
        self.assertEqual(len(history.undo_stack), 1)

    def test_jump_to_rejects_out_of_bounds(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        history.execute(RenameNode("a", "1"))
        self.assert_operation_error(lambda: history.jump_to(-1), "jump_to")
        self.assert_operation_error(lambda: history.jump_to(2), "jump_to")

    def test_jump_to_rejects_non_integer_indices(self) -> None:
        history = EditorHistory(make_document())
        for value in (True, False, 1.0, "1", None):
            with self.subTest(value=value):
                self.assert_operation_error(lambda value=value: history.jump_to(value), "jump_to")  # type: ignore[arg-type]


class HistoryCoalescingTests(HistoryTestCase):
    def test_coalescing_disabled_keeps_separate_move_entries(self) -> None:
        history = EditorHistory(make_document(), coalesce_moves=False, clock=lambda: TICK)
        history.execute(MoveNodes.relative(["a"], 5, 5))
        history.execute(MoveNodes.relative(["a"], 10, -2))
        self.assertEqual(len(history.undo_stack), 2)
        self.assertEqual(history.document.nodes[0].position, Point(15, 3))

    def test_coalescing_enabled_merges_relative_moves(self) -> None:
        history = EditorHistory(make_document(), coalesce_moves=True, clock=SteppingClock())
        history.execute(MoveNodes.relative(["a"], 5, 5))
        history.execute(MoveNodes.relative(["a"], 10, -2))
        self.assertEqual(len(history.undo_stack), 1)
        entry = history.undo_stack[0]
        self.assertEqual(entry.operation, MoveNodes.relative(["a"], 15, 3))
        self.assertEqual(entry.sequence, 1)
        self.assertEqual(entry.before.nodes[0].position, Point(0, 0))
        self.assertEqual(entry.after.nodes[0].position, Point(15, 3))
        self.assertGreater(entry.timestamp, TICK + timedelta(seconds=1))

    def test_coalesced_relative_undo_restores_original_position(self) -> None:
        history = EditorHistory(make_document(), coalesce_moves=True, clock=lambda: TICK)
        history.execute(MoveNodes.relative(["a"], 5, 5))
        history.execute(MoveNodes.relative(["a"], 10, -2))
        restored = history.undo()
        self.assertEqual(restored.nodes[0].position, Point(0, 0))
        self.assertEqual(history.redo_stack[0].operation, MoveNodes.relative(["a"], 15, 3))
        self.assertEqual(history.redo().nodes[0].position, Point(15, 3))

    def test_coalescing_enabled_merges_absolute_moves(self) -> None:
        history = EditorHistory(make_document(), coalesce_moves=True, clock=lambda: TICK)
        history.execute(MoveNodes.absolute({"a": Point(1, 1), "b": Point(2, 2)}))
        history.execute(MoveNodes.absolute({"b": Point(20, 20), "a": Point(10, 10)}))
        self.assertEqual(len(history.undo_stack), 1)
        self.assertEqual(
            history.undo_stack[0].operation,
            MoveNodes.absolute({"a": Point(10, 10), "b": Point(20, 20)}),
        )
        restored = history.undo()
        self.assertEqual(restored.nodes[0].position, Point(0, 0))
        self.assertEqual(restored.nodes[1].position, Point(100, 0))

    def test_coalescing_requires_matching_node_set(self) -> None:
        history = EditorHistory(make_document(), coalesce_moves=True, clock=lambda: TICK)
        history.execute(MoveNodes.relative(["a"], 1, 1))
        history.execute(MoveNodes.relative(["b"], 1, 1))
        history.execute(MoveNodes.relative(["a", "b"], 1, 1))
        self.assertEqual(len(history.undo_stack), 3)

    def test_coalescing_does_not_mix_relative_and_absolute_moves(self) -> None:
        history = EditorHistory(make_document(), coalesce_moves=True, clock=lambda: TICK)
        history.execute(MoveNodes.relative(["a"], 1, 1))
        history.execute(MoveNodes.absolute({"a": Point(5, 5)}))
        self.assertEqual(len(history.undo_stack), 2)

    def test_non_move_command_breaks_move_coalescing_chain(self) -> None:
        history = EditorHistory(make_document(), coalesce_moves=True, clock=lambda: TICK)
        history.execute(MoveNodes.relative(["a"], 1, 1))
        history.execute(RenameNode("b", "Renamed"))
        history.execute(MoveNodes.relative(["a"], 1, 1))
        self.assertEqual(len(history.undo_stack), 3)

    def test_redo_stack_prevents_new_move_from_coalescing(self) -> None:
        history = EditorHistory(make_document(), coalesce_moves=True, clock=lambda: TICK)
        history.execute(MoveNodes.relative(["a"], 1, 1))
        history.execute(RenameNode("b", "Renamed"))
        history.undo()
        self.assertEqual(len(history.undo_stack), 1)
        self.assertEqual(len(history.redo_stack), 1)
        history.execute(MoveNodes.relative(["a"], 2, 2))
        self.assertEqual(len(history.undo_stack), 2)
        self.assertEqual(history.redo_stack, ())
        self.assertEqual(history.undo_stack[-1].operation, MoveNodes.relative(["a"], 2, 2))

    def test_coalescing_works_with_reordered_node_ids(self) -> None:
        history = EditorHistory(make_document(), coalesce_moves=True, clock=lambda: TICK)
        history.execute(MoveNodes.relative(["a", "b"], 1, 2))
        history.execute(MoveNodes.relative(["b", "a"], 3, 4))
        self.assertEqual(len(history.undo_stack), 1)
        self.assertEqual(history.undo_stack[0].operation, MoveNodes.relative(["a", "b"], 4, 6))


class TransactionTests(HistoryTestCase):
    def test_transaction_commits_multiple_operations_as_one_entry(self) -> None:
        document = make_document()
        history = EditorHistory(document, clock=lambda: TICK)
        with history.transaction() as transaction:
            self.assertIsInstance(transaction, Transaction)
            transaction.execute(AddNode(make_node("c")))
            transaction.execute(RenameNode("a", "A"))
        self.assertEqual(len(history.undo_stack), 1)
        entry = history.undo_stack[0]
        self.assertIsInstance(entry.operation, CompositeOperation)
        self.assertEqual(entry.operation.to_dict()["type"], "composite")
        self.assertIs(entry.before, document)
        self.assertIs(entry.after, history.document)
        self.assertEqual(history.document.version, 3)

    def test_transaction_allows_empty_body_without_recording(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        with history.transaction():
            pass
        self.assertEqual(history.undo_stack, ())
        self.assertFalse(history.can_undo())

    def test_transaction_single_operation_is_not_wrapped_in_composite(self) -> None:
        operation = RenameNode("a", "A")
        history = EditorHistory(make_document(), clock=lambda: TICK)
        with history.transaction() as transaction:
            transaction.execute(operation)
        self.assertEqual(history.undo_stack[0].operation, operation)
        self.assertEqual(history.undo_stack[0].operation.to_dict()["type"], "rename_node")

    def test_transaction_description_overrides_entry_description(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        with history.transaction(description="Grouped edit") as transaction:
            transaction.execute(AddNode(make_node("c")))
            transaction.execute(RenameNode("a", "A"))
        entry = history.undo_stack[0]
        self.assertEqual(entry.description, "Grouped edit")
        self.assertEqual(entry.to_dict()["description"], "Grouped edit")
        self.assertEqual(entry.operation.to_dict()["type"], "composite")

    def test_transaction_undo_and_redo_are_atomic(self) -> None:
        document = make_document()
        history = EditorHistory(document, clock=lambda: TICK)
        with history.transaction():
            history.execute(AddNode(make_node("c")))
            history.execute(RenameNode("a", "A"))
        undone = history.undo()
        self.assertEqual(graph_state(undone), graph_state(document))
        redone = history.redo()
        self.assertEqual({node.id for node in redone.nodes}, {"a", "b", "c"})
        self.assertEqual(redone.nodes[0].label, "A")

    def test_transaction_exception_rolls_back_document_and_records_nothing(self) -> None:
        document = make_document()
        history = EditorHistory(document, clock=lambda: TICK)
        with self.assertRaises(RuntimeError):
            with history.transaction() as transaction:
                transaction.execute(AddNode(make_node("c")))
                raise RuntimeError("abort")
        self.assertIs(history.document, document)
        self.assertEqual(history.undo_stack, ())
        self.assertEqual(history.redo_stack, ())

    def test_transaction_failed_operation_rolls_back_and_preserves_redo(self) -> None:
        document = make_document()
        history = EditorHistory(document, clock=lambda: TICK)
        history.execute(RenameNode("a", "A"))
        history.undo()
        self.assertEqual(len(history.redo_stack), 1)
        baseline = history.document
        self.assert_operation_error(
            lambda: self._failing_transaction(history),
        )
        self.assertIs(history.document, baseline)
        self.assertEqual(history.undo_stack, ())
        self.assertEqual(len(history.redo_stack), 1)

    def _failing_transaction(self, history: EditorHistory) -> None:
        with history.transaction() as transaction:
            transaction.execute(AddNode(make_node("c")))
            transaction.execute(RemoveNode("missing"))

    def test_caught_failure_inside_transaction_allows_successful_commit(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        with history.transaction() as transaction:
            transaction.execute(AddNode(make_node("c")))
            with self.assertRaises(EditorOperationError):
                transaction.execute(RemoveNode("missing"))
            transaction.execute(RenameNode("a", "A"))
        self.assertEqual(len(history.undo_stack), 1)
        self.assertEqual(history.undo_stack[0].operation.to_dict()["type"], "composite")
        self.assertEqual({node.id for node in history.document.nodes}, {"a", "b", "c"})

    def test_transaction_commit_clears_redo_stack(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        history.execute(RenameNode("a", "A"))
        history.undo()
        self.assertTrue(history.can_redo())
        with history.transaction() as transaction:
            transaction.execute(RenameNode("a", "B"))
        self.assertFalse(history.can_redo())
        self.assertEqual(len(history.undo_stack), 1)

    def test_nested_transaction_is_rejected(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        with history.transaction() as outer:
            self.assert_operation_error(lambda: history.transaction().__enter__())
            outer.execute(RenameNode("a", "A"))
        self.assertEqual(len(history.undo_stack), 1)

    def test_undo_and_redo_inside_transaction_are_rejected(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        history.execute(RenameNode("a", "A"))
        with history.transaction() as transaction:
            self.assert_operation_error(lambda: history.undo(), "undo")
            self.assert_operation_error(lambda: history.redo(), "redo")
            transaction.execute(RenameNode("a", "B"))
        self.assertEqual(len(history.undo_stack), 2)

    def test_transaction_execute_requires_active_transaction(self) -> None:
        history = EditorHistory(make_document())
        transaction = history.transaction()
        self.assert_operation_error(lambda: transaction.execute(RenameNode("a", "A")), "transaction.execute")
        self.assertFalse(transaction.active)

    def test_transaction_constructor_and_description_validation(self) -> None:
        history = EditorHistory(make_document())
        self.assert_operation_error(lambda: Transaction(None))  # type: ignore[arg-type]
        for description in ("", "   ", 1):
            with self.subTest(description=description):
                self.assert_operation_error(lambda description=description: history.transaction(description=description))  # type: ignore[arg-type]
        self.assertIsInstance(history.begin_transaction(), Transaction)

    def test_reusing_active_transaction_object_is_rejected(self) -> None:
        history = EditorHistory(make_document())
        transaction = history.transaction()
        with transaction:
            self.assert_operation_error(lambda: transaction.__enter__())


class HistorySerializationTests(HistoryTestCase):
    def test_to_dict_empty_history(self) -> None:
        history = EditorHistory(make_document(), capacity=4, coalesce_moves=True)
        self.assertEqual(
            history.to_dict(),
            {
                "capacity": 4,
                "coalesce_moves": True,
                "position": 0,
                "total": 0,
                "can_undo": False,
                "can_redo": False,
                "entries": [],
                "redo_entries": [],
            },
        )

    def test_to_dict_reports_position_total_and_flags(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        history.execute(RenameNode("a", "1"))
        history.execute(RenameNode("a", "2"))
        history.undo()
        payload = history.to_dict()
        self.assertEqual(payload["position"], 1)
        self.assertEqual(payload["total"], 2)
        self.assertTrue(payload["can_undo"])
        self.assertTrue(payload["can_redo"])
        self.assertEqual([entry["sequence"] for entry in payload["entries"]], [1])
        self.assertEqual([entry["sequence"] for entry in payload["redo_entries"]], [2])

    def test_to_dict_redo_entries_are_chronological(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        for label in ("1", "2", "3"):
            history.execute(RenameNode("a", label))
        history.jump_to(0)
        payload = history.to_dict()
        self.assertEqual([entry["sequence"] for entry in payload["entries"]], [])
        self.assertEqual([entry["sequence"] for entry in payload["redo_entries"]], [1, 2, 3])
        self.assertEqual([entry.sequence for entry in history.redo_stack], [3, 2, 1])

    def test_to_dict_entries_omit_document_snapshots(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        history.execute(RenameNode("a", "1"))
        entry_payload = history.to_dict()["entries"][0]
        self.assertNotIn("before", entry_payload)
        self.assertNotIn("after", entry_payload)
        self.assertEqual(entry_payload["before_version"], 1)
        self.assertEqual(entry_payload["after_version"], 2)

    def test_custom_transaction_description_is_serialized(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        with history.transaction(description="Custom") as transaction:
            transaction.execute(AddNode(make_node("c")))
            transaction.execute(RenameNode("a", "A"))
        entry_payload = history.to_dict()["entries"][0]
        self.assertEqual(entry_payload["description"], "Custom")
        self.assertEqual(entry_payload["operation"]["type"], "composite")

    def test_to_dict_returns_fresh_lists(self) -> None:
        history = EditorHistory(make_document(), clock=lambda: TICK)
        history.execute(RenameNode("a", "1"))
        payload = history.to_dict()
        payload["entries"].clear()
        payload["entries"].append({"mutated": True})
        self.assertEqual(len(history.undo_stack), 1)
        self.assertEqual(len(history.to_dict()["entries"]), 1)


if __name__ == "__main__":
    unittest.main()

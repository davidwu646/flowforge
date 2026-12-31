"""Undo/redo history and transactional command execution for editor documents."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ._core import (
    format_timestamp,
    normalize_timestamp,
    require_non_empty_string,
    require_string,
    utc_now,
)
from .document import EditorDocument
from .errors import EditorError, EditorOperationError
from .operations import MoveNodes, Operation, operation_to_dict


def _history_error(message: str, operation: str, **details: Any) -> EditorOperationError:
    if "resource" in details or "identifier" in details:
        details = {"details": details}
    return EditorOperationError(message, operation=operation, details=details)


def _validate_document(document: object, operation: str) -> EditorDocument:
    if not isinstance(document, EditorDocument):
        raise _history_error(
            f"{operation} expects an EditorDocument",
            operation,
            value_type=type(document).__name__,
        )
    return document


def _positive_int(value: object, *, field: str, model: str, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _history_error(
            f"{model}.{field} must be an integer",
            model,
            field=field,
            value_type=type(value).__name__,
        )
    minimum = 0 if allow_zero else 1
    if value < minimum:
        raise _history_error(
            f"{model}.{field} must be at least {minimum}",
            model,
            field=field,
            value=value,
        )
    return value


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    """One undoable command, its before/after images, and metadata."""

    operation: Operation
    before: EditorDocument
    after: EditorDocument
    timestamp: datetime
    sequence: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.operation, Operation):
            raise _history_error(
                "HistoryEntry.operation must be an Operation",
                "HistoryEntry",
                value_type=type(self.operation).__name__,
            )
        _validate_document(self.before, "HistoryEntry")
        _validate_document(self.after, "HistoryEntry")
        try:
            timestamp = normalize_timestamp(self.timestamp, field_name="timestamp")
        except EditorError as exc:
            raise _history_error("HistoryEntry.timestamp is invalid", "HistoryEntry") from exc
        object.__setattr__(self, "timestamp", timestamp)
        object.__setattr__(
            self,
            "sequence",
            _positive_int(self.sequence, field="sequence", model="HistoryEntry", allow_zero=True),
        )

    @property
    def description(self) -> str:
        """Human-readable command description."""

        return self.operation.describe()

    @property
    def command(self) -> Operation:
        """Alias for the stored operation."""

        return self.operation

    def to_dict(self) -> dict[str, Any]:
        """Serialize entry metadata; document snapshots are intentionally omitted."""

        return {
            "sequence": self.sequence,
            "description": self.description,
            "operation": operation_to_dict(self.operation),
            "timestamp": format_timestamp(self.timestamp),
            "before_version": self.before.version,
            "after_version": self.after.version,
        }


def _move_signature(operation: Operation) -> frozenset[str] | tuple[Any, ...] | None:
    if not isinstance(operation, MoveNodes):
        return None
    if operation.targets:
        return ("absolute", tuple(sorted(operation.node_ids)))
    return ("relative", tuple(sorted(operation.node_ids)))


def _attempt_coalesce(previous: Operation, current: Operation) -> Operation | None:
    signature = _move_signature(previous)
    if signature is None or signature != _move_signature(current):
        return None
    assert isinstance(previous, MoveNodes) and isinstance(current, MoveNodes)
    if previous.targets:
        current_positions = dict(current.targets)
        return MoveNodes.absolute(
            [(node_id, current_positions[node_id]) for node_id, _ in previous.targets]
        )
    return MoveNodes.relative(
        previous.node_ids, previous.dx + current.dx, previous.dy + current.dy
    )


class EditorHistory:
    """Bounded undo/redo history over immutable editor documents."""

    def __init__(
        self,
        document: EditorDocument,
        *,
        capacity: int = 100,
        max_entries: int | None = None,
        max_size: int | None = None,
        coalesce_moves: bool = False,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._document = _validate_document(document, "EditorHistory")
        if max_entries is not None:
            capacity = max_entries
        if max_size is not None:
            capacity = max_size
        self._capacity = _positive_int(capacity, field="capacity", model="EditorHistory")
        if not isinstance(coalesce_moves, bool):
            raise _history_error(
                "EditorHistory.coalesce_moves must be a boolean",
                "EditorHistory",
                value_type=type(coalesce_moves).__name__,
            )
        self._coalesce_moves = coalesce_moves
        if clock is not None and not callable(clock):
            raise _history_error(
                "EditorHistory.clock must be callable",
                "EditorHistory",
                value_type=type(clock).__name__,
            )
        self._clock = clock if clock is not None else utc_now
        self._undo: list[HistoryEntry] = []
        self._redo: list[HistoryEntry] = []
        self._next_sequence = 1
        self._transaction_depth = 0
        self._transaction_operations: list[Operation] = []
        self._transaction_before: EditorDocument | None = None
        self._transaction_after: EditorDocument | None = None

    @property
    def document(self) -> EditorDocument:
        """Return the current document."""

        return self._document

    @property
    def current(self) -> EditorDocument:
        """Alias for :attr:`document`."""

        return self._document

    @property
    def current_document(self) -> EditorDocument:
        """Alias for :attr:`document`."""

        return self._document

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def max_entries(self) -> int:
        return self._capacity

    @property
    def coalesce_moves(self) -> bool:
        return self._coalesce_moves

    @property
    def undo_stack(self) -> tuple[HistoryEntry, ...]:
        """Return undo entries from oldest to newest."""

        return tuple(self._undo)

    @property
    def redo_stack(self) -> tuple[HistoryEntry, ...]:
        """Return redo entries from nearest to farthest."""

        return tuple(self._redo)

    @property
    def history(self) -> tuple[HistoryEntry, ...]:
        """Alias for the committed undo entries."""

        return tuple(self._undo)

    def can_undo(self) -> bool:
        return bool(self._undo)

    def can_redo(self) -> bool:
        return bool(self._redo)

    def _now(self) -> datetime:
        value = self._clock()
        try:
            return normalize_timestamp(value, field_name="clock")
        except EditorError as exc:
            raise _history_error("history clock returned an invalid timestamp", "execute") from exc

    def _apply_operation(self, operation: Operation, document: EditorDocument) -> EditorDocument:
        if not isinstance(operation, Operation):
            raise _history_error(
                "history expects an Operation",
                "execute",
                value_type=type(operation).__name__,
            )
        try:
            result = operation.apply(document)
        except Exception as exc:
            if isinstance(exc, EditorOperationError):
                raise
            raise _history_error(
                f"{operation.describe()} failed: {exc}",
                "execute",
                cause=type(exc).__name__,
            ) from exc
        if not isinstance(result, EditorDocument):
            raise _history_error("operation.apply must return an EditorDocument", "execute")
        return result

    def _record(self, entry: HistoryEntry) -> None:
        self._undo.append(entry)
        overflow = len(self._undo) - self._capacity
        if overflow > 0:
            del self._undo[:overflow]
        self._redo.clear()

    def execute(self, operation: Operation) -> EditorDocument:
        """Apply an operation, record history, and return the new document."""

        if self._transaction_depth:
            before = self._document
            after = self._apply_operation(operation, before)
            self._transaction_operations.append(operation)
            if self._transaction_before is None:
                self._transaction_before = before
            self._transaction_after = after
            self._document = after
            return after

        before = self._document
        after = self._apply_operation(operation, before)
        timestamp = self._now()
        if (
            self._coalesce_moves
            and self._undo
            and not self._redo
            and self._undo[-1].after == before
        ):
            merged = _attempt_coalesce(self._undo[-1].operation, operation)
            if merged is not None:
                entry = HistoryEntry(
                    operation=merged,
                    before=self._undo[-1].before,
                    after=after,
                    timestamp=timestamp,
                    sequence=self._undo[-1].sequence,
                )
                self._undo[-1] = entry
                self._document = after
                return after
        entry = HistoryEntry(
            operation=operation,
            before=before,
            after=after,
            timestamp=timestamp,
            sequence=self._next_sequence,
        )
        self._next_sequence += 1
        self._record(entry)
        self._document = after
        return after

    def undo(self) -> EditorDocument:
        """Undo the most recent command and return the restored document."""

        if self._transaction_depth:
            raise _history_error(
                "cannot undo while a transaction is active", "undo"
            )
        if not self._undo:
            raise _history_error("cannot undo: history is empty", "undo", reason="empty")
        entry = self._undo[-1]
        try:
            current = entry.operation.invert(entry.before).apply(entry.after)
        except Exception as exc:
            raise _history_error(f"undo failed: {exc}", "undo") from exc
        if not isinstance(current, EditorDocument):
            raise _history_error("inverse operation must return an EditorDocument", "undo")
        self._undo.pop()
        self._redo.append(entry)
        self._document = current
        return current

    def redo(self) -> EditorDocument:
        """Redo the next undone command and return the resulting document."""

        if self._transaction_depth:
            raise _history_error(
                "cannot redo while a transaction is active", "redo"
            )
        if not self._redo:
            raise _history_error("cannot redo: history is empty", "redo", reason="empty")
        entry = self._redo[-1]
        try:
            current = entry.operation.apply(self._document)
        except Exception as exc:
            raise _history_error(f"redo failed: {exc}", "redo") from exc
        if not isinstance(current, EditorDocument):
            raise _history_error("operation must return an EditorDocument", "redo")
        self._redo.pop()
        self._undo.append(entry)
        self._document = current
        return current

    def jump_to(self, index: int) -> EditorDocument:
        """Move to a history boundary; 0 is initial, n is the latest state."""

        total = len(self._undo) + len(self._redo)
        if isinstance(index, bool) or not isinstance(index, int):
            raise _history_error("jump_to index must be an integer", "jump_to")
        if index < 0 or index > total:
            raise _history_error(
                f"jump_to index {index} is out of bounds for history length {total}",
                "jump_to",
                index=index,
                length=total,
            )
        target_undo = index
        while len(self._undo) > target_undo:
            self.undo()
        while len(self._undo) < target_undo:
            self.redo()
        return self._document

    def clear(self) -> None:
        """Discard all undo/redo entries while retaining the current document."""

        self._undo.clear()
        self._redo.clear()
        self._next_sequence = 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize history metadata without embedding document snapshots."""

        return {
            "capacity": self._capacity,
            "coalesce_moves": self._coalesce_moves,
            "position": len(self._undo),
            "total": len(self._undo) + len(self._redo),
            "can_undo": self.can_undo(),
            "can_redo": self.can_redo(),
            "entries": [entry.to_dict() for entry in self._undo],
            "redo_entries": [entry.to_dict() for entry in reversed(self._redo)],
        }

    def begin_transaction(self) -> Transaction:
        """Return a context manager that commits as one history entry."""

        return Transaction(self)

    def transaction(self, *, description: str | None = None) -> Transaction:
        """Return a transaction context manager."""

        return Transaction(self, description=description)


class Transaction:
    """Context manager grouping commands into one atomic history entry."""

    def __init__(self, history: EditorHistory, *, description: str | None = None) -> None:
        if not isinstance(history, EditorHistory):
            raise _history_error("Transaction expects an EditorHistory", "transaction")
        if description is not None:
            try:
                description = require_string(
                    description, field="description", model="Transaction"
                )
                if not description.strip():
                    raise _history_error(
                        "Transaction.description must not be empty",
                        "transaction",
                        field="description",
                    )
            except EditorError as exc:
                if isinstance(exc, EditorOperationError):
                    raise
                raise _history_error(
                    "Transaction.description must be a string",
                    "transaction",
                    field="description",
                ) from exc
        self._history = history
        self._description = description
        self._active = False

    @property
    def active(self) -> bool:
        return self._active

    def __enter__(self) -> Transaction:
        if self._active:
            raise _history_error("Transaction is already active", "transaction")
        if self._history._transaction_depth:
            raise _history_error(
                "nested transactions are not supported", "transaction"
            )
        self._active = True
        self._history._transaction_depth = 1
        self._history._transaction_operations = []
        self._history._transaction_before = self._history._document
        self._history._transaction_after = self._history._document
        return self

    def execute(self, operation: Operation) -> EditorDocument:
        if not self._active:
            raise _history_error("Transaction is not active", "transaction.execute")
        return self._history.execute(operation)

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        history = self._history
        before = history._transaction_before
        operations = tuple(history._transaction_operations)
        history._transaction_depth = 0
        history._transaction_operations = []
        history._transaction_before = None
        history._transaction_after = None
        self._active = False
        if exc_type is not None:
            if before is not None:
                history._document = before
            return False
        if not operations or before is None:
            return False
        after = history._document
        try:
            timestamp = history._now()
            if len(operations) == 1:
                command: Operation = operations[0]
            else:
                from .operations import CompositeOperation

                command = CompositeOperation(operations)
            if self._description is not None:
                command = _DescribedOperation(command, self._description)
            entry = HistoryEntry(
                operation=command,
                before=before,
                after=after,
                timestamp=timestamp,
                sequence=history._next_sequence,
            )
        except Exception:
            history._document = before
            raise
        history._next_sequence += 1
        history._record(entry)
        return False


@dataclass(frozen=True, slots=True)
class _DescribedOperation(Operation):
    """Internal wrapper overriding the description of a transaction command."""

    operation: Operation
    description_text: str

    def __post_init__(self) -> None:
        if not isinstance(self.operation, Operation):
            raise _history_error("described operation must wrap an Operation", "transaction")
        try:
            require_non_empty_string(
                self.description_text, field="description", model="Transaction"
            )
        except EditorError as exc:
            raise _history_error("transaction description is invalid", "transaction") from exc

    def apply(self, document: EditorDocument) -> EditorDocument:
        return self.operation.apply(document)

    def invert(self, document_before: EditorDocument) -> Operation:
        return self.operation.invert(document_before)

    def describe(self) -> str:
        return self.description_text

    def to_dict(self) -> dict[str, Any]:
        return operation_to_dict(self.operation)


__all__ = [
    "EditorHistory",
    "HistoryEntry",
    "Transaction",
]

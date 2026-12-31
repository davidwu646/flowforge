"""Application service for the editor document API."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from contextlib import contextmanager
from typing import Any

from .. import editor
from ..editor.errors import (
    EditorDuplicateError,
    EditorError,
    EditorPatchConflictError,
)
from ..editor import interchange as editor_interchange
from .errors import (
    BadRequest,
    Conflict,
    EditorApiError,
    NotFound,
    ValidationError,
    version_conflict,
)
from .store import DocumentSnapshot, EditorDocumentStore, Page


_FORMAT_ALIASES = {
    None: "native",
    "": "native",
    "native": "native",
    "flowforge-editor": "native",
    "generic": "generic",
    "flowforge-generic": "generic",
    "n8n": "n8n",
}


@contextmanager
def _translate_editor_errors():
    """Translate editor model exceptions into the public editor API errors."""

    try:
        yield
    except EditorApiError:
        raise
    except EditorDuplicateError as exc:
        raise Conflict(str(exc), code=exc.code) from exc
    except EditorPatchConflictError as exc:
        raise Conflict(str(exc), code=exc.code) from exc
    except EditorError as exc:
        code = getattr(exc, "code", None) or "VALIDATION_ERROR"
        raise ValidationError(str(exc), code=code) from exc
    except (TypeError, ValueError) as exc:
        raise ValidationError(str(exc)) from exc


def _normalize_format(value: object, *, default: str = "native") -> str:
    if value is None or value == "":
        return default
    if not isinstance(value, str):
        raise ValidationError("format must be a string")
    normalized = value.strip().lower()
    result = _FORMAT_ALIASES.get(normalized)
    if result is None:
        raise ValidationError(f"unsupported interchange format {value!r}")
    return result


def _decode_json(value: object, *, label: str) -> Any:
    if isinstance(value, (bytes, bytearray)):
        try:
            value = bytes(value).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError(f"{label} must be valid UTF-8 JSON") from exc
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"{label} must be valid JSON: {exc.msg}") from exc
    return value


def _coerce_document(value: object, *, document_id: str | None = None) -> editor.EditorDocument:
    value = _decode_json(value, label="document")
    if isinstance(value, editor.EditorDocument):
        document = value
    elif isinstance(value, Mapping):
        raw = value
        nested = raw.get("document")
        if isinstance(nested, editor.EditorDocument):
            document = nested
        else:
            if isinstance(nested, Mapping):
                raw = nested
            payload = dict(raw)
            if document_id is not None:
                raw_id = payload.get("id")
                if raw_id is not None and raw_id != document_id:
                    raise ValidationError(
                        f"document id {raw_id!r} does not match path id {document_id!r}"
                    )
                payload["id"] = document_id
            try:
                document = editor.document_from_dict(payload)
            except EditorApiError:
                raise
            except EditorError as exc:
                code = getattr(exc, "code", None) or "VALIDATION_ERROR"
                raise ValidationError(str(exc), code=code) from exc
            except (TypeError, ValueError) as exc:
                raise ValidationError(str(exc)) from exc
    else:
        raise ValidationError("document must be an EditorDocument or mapping")

    if document_id is not None and document.id != document_id:
        raise ValidationError(
            f"document id {document.id!r} does not match path id {document_id!r}"
        )
    return document


def _coerce_layout_options(value: object) -> editor.LayoutOptions | None:
    if value is None:
        return None
    if isinstance(value, editor.LayoutOptions):
        return value
    if not isinstance(value, Mapping):
        raise ValidationError("layout options must be a mapping or LayoutOptions")
    payload = dict(value)
    if "options" in payload and len(payload) == 1 and isinstance(payload["options"], Mapping):
        payload = dict(payload["options"])
    pinned = payload.get("pinned")
    if pinned is not None:
        if isinstance(pinned, (str, bytes)) or not hasattr(pinned, "__iter__"):
            raise ValidationError("layout options 'pinned' must be an iterable of node ids")
        payload["pinned"] = frozenset(pinned)
    try:
        return editor.LayoutOptions(**payload)
    except EditorApiError:
        raise
    except EditorError as exc:
        code = getattr(exc, "code", None) or "VALIDATION_ERROR"
        raise ValidationError(str(exc), code=code) from exc
    except (TypeError, ValueError) as exc:
        raise ValidationError(str(exc)) from exc


def _detect_import_format(payload: object) -> str:
    if isinstance(payload, editor.EditorDocument):
        return "native"
    if not isinstance(payload, Mapping):
        raise ValidationError("import data must be a mapping, JSON text, or EditorDocument")
    raw_format = payload.get("format")
    if raw_format is not None:
        return _normalize_format(raw_format)
    if "connections" in payload and "nodes" in payload:
        return "n8n"
    nodes = payload.get("nodes")
    if isinstance(nodes, (list, tuple)) and nodes:
        first = nodes[0]
        if isinstance(first, Mapping):
            if "parameters" in first:
                return "n8n"
            if "x" in first or "y" in first or "data" in first:
                return "generic"
    if "document" in payload and isinstance(payload["document"], Mapping):
        return "generic"
    if any(key in payload for key in ("schema_version", "id", "viewport", "created", "updated")):
        return "native"
    return "generic"


class EditorService:
    """Stateful service coordinating document storage, history, and editor tools."""

    def __init__(self, store: EditorDocumentStore):
        self.store = store
        self._histories: dict[str, editor.EditorHistory] = {}
        self._history_versions: dict[str, int] = {}

    def _require(self, document_id: str, *, include_deleted: bool = False) -> editor.EditorDocument:
        document = self.store.get(document_id, include_deleted=include_deleted)
        if document is None:
            raise NotFound(document_id)
        return document

    @staticmethod
    def _check_expected(document: editor.EditorDocument, expected_version: int | None) -> None:
        if expected_version is None:
            return
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise ValidationError("expected_version must be an integer")
        if document.version != expected_version:
            raise version_conflict(document.id, expected_version, document.version)

    def _reset_history(self, document: editor.EditorDocument) -> None:
        self._histories[document.id] = editor.EditorHistory(document)
        self._history_versions[document.id] = document.version

    def _history_for(self, document: editor.EditorDocument) -> editor.EditorHistory:
        tracked = self._history_versions.get(document.id)
        history = self._histories.get(document.id)
        if history is None or tracked != document.version:
            history = editor.EditorHistory(document)
            self._histories[document.id] = history
            self._history_versions[document.id] = document.version
        return history

    def _drop_history(self, document_id: str) -> None:
        self._histories.pop(document_id, None)
        self._history_versions.pop(document_id, None)

    def create_document(self, data: object) -> editor.EditorDocument:
        document = _coerce_document(data)
        with _translate_editor_errors():
            stored = self.store.create(document)
        self._reset_history(stored)
        return stored

    def get(self, document_id: str, *, include_deleted: bool = False) -> editor.EditorDocument:
        return self._require(document_id, include_deleted=include_deleted)

    def list(
        self,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Page[editor.EditorDocument]:
        return self.store.list(search=search, limit=limit, offset=offset)

    def update(
        self,
        document_id: str,
        document: object,
        expected_version: int | None = None,
    ) -> editor.EditorDocument:
        current = self._require(document_id)
        self._check_expected(current, expected_version)
        updated = _coerce_document(document, document_id=document_id)
        with _translate_editor_errors():
            stored = self.store.update(
                updated,
                expected_version=expected_version,
                action="update",
            )
        self._reset_history(stored)
        return stored

    def delete(
        self,
        document_id: str,
        expected_version: int | None = None,
    ) -> editor.EditorDocument:
        current = self._require(document_id)
        self._check_expected(current, expected_version)
        with _translate_editor_errors():
            deleted = self.store.delete(document_id, expected_version=expected_version)
        self._drop_history(document_id)
        return deleted

    def duplicate(
        self,
        document_id: str,
        expected_version: int | None = None,
    ) -> editor.EditorDocument:
        source = self._require(document_id)
        self._check_expected(source, expected_version)
        base_id = f"{source.id}-copy"
        candidate_id = base_id
        suffix = 2
        while self.store.get(candidate_id, include_deleted=True) is not None:
            candidate_id = f"{base_id}-{suffix}"
            suffix += 1
        name = f"{source.name} (copy)" if source.name else "Copy"
        duplicated = dataclasses.replace(
            source,
            id=candidate_id,
            name=name,
            version=1,
            created=None,
            updated=None,
        )
        with _translate_editor_errors():
            stored = self.store.create(duplicated)
        self._reset_history(stored)
        return stored

    def _deserialize_operations(self, operations: object) -> list[editor.Operation]:
        if isinstance(operations, Mapping) and "operations" in operations:
            operations = operations["operations"]
        if not isinstance(operations, (list, tuple)):
            raise ValidationError("operations must be a list of operation mappings")
        result: list[editor.Operation] = []
        with _translate_editor_errors():
            for item in operations:
                if isinstance(item, editor.Operation):
                    result.append(item)
                elif isinstance(item, Mapping):
                    result.append(editor.operation_from_dict(dict(item)))
                else:
                    raise ValidationError("each operation must be a mapping or Operation")
        return result

    def apply_operations(
        self,
        document_id: str,
        operations: object,
        expected_version: int | None = None,
    ) -> editor.EditorDocument:
        current = self._require(document_id)
        self._check_expected(current, expected_version)
        parsed = self._deserialize_operations(operations)
        if not parsed:
            return current

        history = self._history_for(current)
        guard = expected_version if expected_version is not None else current.version
        try:
            detached = editor.EditorHistory(current)
            with detached.transaction(description=f"apply {len(parsed)} operations") as tx:
                for operation in parsed:
                    tx.execute(operation)
            candidate = detached.current_document
        except EditorError as exc:
            code = getattr(exc, "code", None) or "VALIDATION_ERROR"
            raise ValidationError(str(exc), code=code) from exc

        with _translate_editor_errors():
            stored = self.store.update(
                candidate,
                expected_version=guard,
                action="apply_operations",
            )

        try:
            with history.transaction(description=f"apply {len(parsed)} operations") as tx:
                for operation in parsed:
                    tx.execute(operation)
        except EditorError as exc:
            self._reset_history(stored)
            code = getattr(exc, "code", None) or "VALIDATION_ERROR"
            raise ValidationError(str(exc), code=code) from exc
        self._history_versions[document_id] = stored.version
        return stored

    def undo(
        self,
        document_id: str,
        expected_version: int | None = None,
    ) -> editor.EditorDocument:
        current = self._require(document_id)
        self._check_expected(current, expected_version)
        history = self._history_for(current)
        if not history.can_undo():
            raise Conflict("nothing to undo", code="NOTHING_TO_UNDO")
        guard = expected_version if expected_version is not None else current.version
        with _translate_editor_errors():
            previous = history.undo()
            try:
                stored = self.store.update(previous, expected_version=guard, action="undo")
            except Exception:
                history.redo()
                raise
        self._history_versions[document_id] = stored.version
        return stored

    def redo(
        self,
        document_id: str,
        expected_version: int | None = None,
    ) -> editor.EditorDocument:
        current = self._require(document_id)
        self._check_expected(current, expected_version)
        history = self._history_for(current)
        if not history.can_redo():
            raise Conflict("nothing to redo", code="NOTHING_TO_REDO")
        guard = expected_version if expected_version is not None else current.version
        with _translate_editor_errors():
            following = history.redo()
            try:
                stored = self.store.update(following, expected_version=guard, action="redo")
            except Exception:
                history.undo()
                raise
        self._history_versions[document_id] = stored.version
        return stored

    def layout(
        self,
        document_id: str,
        options: object = None,
        expected_version: int | None = None,
    ) -> editor.EditorDocument:
        current = self._require(document_id)
        self._check_expected(current, expected_version)
        normalized_options = _coerce_layout_options(options)
        guard = expected_version if expected_version is not None else current.version
        with _translate_editor_errors():
            result = editor.layout(current, normalized_options)
            laid_out = editor.apply_layout(current, result)
            stored = self.store.update(laid_out, expected_version=guard, action="layout")
        self._reset_history(stored)
        return stored

    def compile(self, document_id: str) -> dict[str, Any]:
        document = self._require(document_id)
        with _translate_editor_errors():
            return editor.compile_document(document).to_dict()

    def lint(self, document_id: str) -> list[dict[str, Any]]:
        document = self._require(document_id)
        with _translate_editor_errors():
            return [diagnostic.to_dict() for diagnostic in editor.lint(document)]

    def export_document(self, document_id: str, format: str | None = "native") -> dict[str, Any]:
        document = self._require(document_id)
        normalized = _normalize_format(format)
        exporters = {
            "native": editor_interchange.export_native,
            "generic": editor_interchange.export_generic,
            "n8n": editor_interchange.export_n8n,
        }
        with _translate_editor_errors():
            return exporters[normalized](document)

    @staticmethod
    def _same_document_content(
        left: editor.EditorDocument,
        right: editor.EditorDocument,
    ) -> bool:
        left_data = left.to_dict()
        right_data = right.to_dict()
        for key in ("version", "created", "updated"):
            left_data.pop(key, None)
            right_data.pop(key, None)
        return left_data == right_data

    def _persist_import(
        self,
        result: editor_interchange.ImportResult,
    ) -> editor_interchange.ImportResult:
        document = result.document
        active = self.store.get(document.id)
        if active is not None:
            if self._same_document_content(active, document):
                return editor_interchange.ImportResult(
                    document=active,
                    warnings=result.warnings,
                    stripped_fields=result.stripped_fields,
                )
            raise Conflict(
                f"Editor document '{document.id}' already exists",
                code="DOCUMENT_ALREADY_EXISTS",
                details={"resource": "editor_document", "id": document.id},
            )
        existing = self.store.get(document.id, include_deleted=True)
        if existing is not None:
            raise Conflict(
                f"Editor document '{document.id}' already exists",
                code="DOCUMENT_ALREADY_EXISTS",
                details={"resource": "editor_document", "id": document.id},
            )
        with _translate_editor_errors():
            stored = self.store.create(document)
        self._reset_history(stored)
        return editor_interchange.ImportResult(
            document=stored,
            warnings=result.warnings,
            stripped_fields=result.stripped_fields,
        )

    def import_document(
        self,
        data: object,
        format: str | None = None,
    ) -> editor_interchange.ImportResult:
        if isinstance(data, editor.EditorDocument):
            return self._persist_import(editor_interchange.ImportResult(document=data))
        decoded = _decode_json(data, label="import data")
        if not isinstance(decoded, Mapping):
            raise ValidationError("import data must be a mapping")
        normalized = (
            _normalize_format(format)
            if format not in (None, "")
            else _detect_import_format(decoded)
        )

        with _translate_editor_errors():
            if normalized == "native" and not (
                "format" in decoded or "document" in decoded or "checksum" in decoded
            ):
                try:
                    document = editor.document_from_dict(dict(decoded))
                except EditorError as exc:
                    code = getattr(exc, "code", None) or "VALIDATION_ERROR"
                    raise ValidationError(str(exc), code=code) from exc
                return self._persist_import(editor_interchange.ImportResult(document=document))

            importers = {
                "native": editor_interchange.import_native,
                "generic": editor_interchange.import_generic,
                "n8n": editor_interchange.import_n8n,
            }
            return self._persist_import(importers[normalized](decoded))


__all__ = ["EditorService"]

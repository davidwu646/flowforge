"""Pure command functions for the visual editor CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping

from .editor import (
    EditorDocument,
    EditorError,
    EditorLayoutError,
    EditorSerializationError,
    apply_layout,
    compile_document,
    document_to_dict,
    export_generic,
    export_n8n,
    export_native,
    has_errors,
    import_generic,
    import_n8n,
    import_native,
    layout_document,
    lint,
    loads,
    minimap_bounds,
)

EXIT_OK = 0
EXIT_RUNTIME_ERROR = 1
EXIT_INPUT_ERROR = 2

_EXPORTERS = {
    "generic": export_generic,
    "n8n": export_n8n,
    "native": export_native,
}
_IMPORTERS = {
    "generic": import_generic,
    "n8n": import_n8n,
    "native": import_native,
}
_FORMAT_ALIASES = {
    "flowforge-editor": "native",
    "flowforge-generic": "generic",
    "n8n-workflow": "n8n",
}

Writer = Callable[[str], Any] | Any


def _write_text(writer: Writer, text: str) -> None:
    if callable(writer):
        writer(text)
        return
    write = getattr(writer, "write", None)
    if not callable(write):
        raise TypeError("writer must be callable or provide write(text)")
    write(text)
    flush = getattr(writer, "flush", None)
    if callable(flush):
        flush()


def _emit(writer: Writer, payload: Mapping[str, Any]) -> None:
    _write_text(
        writer,
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
        + "\n",
    )


def _error_payload(code: str, message: str, details: Mapping[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"code": code, "message": message}
    if details:
        payload["details"] = dict(details)
    return payload


def _is_json_syntax_error(error: EditorSerializationError) -> bool:
    cause = error.__cause__
    return isinstance(cause, (json.JSONDecodeError, UnicodeDecodeError, ValueError))


def _friendly_errors(writer: Writer, action: str, path: object):
    class _Context:
        def __enter__(self):
            return None

        def __exit__(self, exc_type, error, traceback):
            if error is None:
                return False
            if isinstance(error, EditorSerializationError):
                payload = _error_payload(
                    "EDITOR_PARSE_ERROR"
                    if _is_json_syntax_error(error)
                    else "EDITOR_VALIDATION_ERROR",
                    f"Unable to {action} {path}: {error}",
                    {"path": str(path), "cause": dict(error.details)},
                )
            elif isinstance(error, json.JSONDecodeError):
                payload = _error_payload(
                    "EDITOR_PARSE_ERROR",
                    f"Unable to {action} {path}: {error}",
                    {"path": str(path)},
                )
            elif isinstance(error, EditorError):
                payload = _error_payload(
                    str(getattr(error, "code", "EDITOR_ERROR")),
                    f"Unable to {action} {path}: {error}",
                    {"path": str(path), **dict(error.details)},
                )
            elif isinstance(error, (OSError, UnicodeError)):
                reason = getattr(error, "strerror", None) or str(error)
                payload = _error_payload(
                    "EDITOR_IO_ERROR",
                    f"Unable to {action} {path}: {reason}",
                    {"path": str(path)},
                )
            elif isinstance(error, (json.JSONDecodeError, ValueError)):
                payload = _error_payload(
                    "EDITOR_INPUT_ERROR",
                    f"Unable to {action} {path}: {error}",
                    {"path": str(path)},
                )
            else:
                return False
            _emit(writer, {"error": payload})
            exit_code = (
                EXIT_RUNTIME_ERROR
                if isinstance(error, EditorLayoutError)
                else EXIT_INPUT_ERROR
            )
            raise _HandledError(exit_code) from error

    return _Context()


class _HandledError(Exception):
    def __init__(self, exit_code: int) -> None:
        self.exit_code = exit_code
        super().__init__(exit_code)


def _normalize_format(format_name: object) -> str:
    if not isinstance(format_name, str) or not format_name.strip():
        raise EditorSerializationError("format must be one of generic, n8n, or native")
    normalized = format_name.strip().lower().replace("_", "-")
    normalized = _FORMAT_ALIASES.get(normalized, normalized)
    if normalized not in _EXPORTERS:
        raise EditorSerializationError(
            f"unsupported format {format_name!r}; expected generic, n8n, or native"
        )
    return normalized


def _load_document(path: str) -> tuple[EditorDocument, str]:
    file_path = Path(path)
    text = file_path.read_text(encoding="utf-8")
    return loads(text), text


def _write_json(path: str, payload: Mapping[str, Any]) -> None:
    output_path = Path(path)
    if output_path.parent != Path("."):
        output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def _stats_payload(document: EditorDocument) -> dict[str, Any]:
    node_count = len(document.nodes)
    edge_count = len(document.edges)
    group_count = len(document.groups)
    return {
        "document_id": document.id,
        "document_version": document.version,
        "nodes": node_count,
        "edges": edge_count,
        "groups": group_count,
        "node_count": node_count,
        "edge_count": edge_count,
        "group_count": group_count,
        "bounds": minimap_bounds(document).to_dict(),
    }


def _run(writer: Writer, action: str, path: object, operation: Callable[[], int]) -> int:
    try:
        with _friendly_errors(writer, action, path):
            return operation()
    except _HandledError as error:
        return error.exit_code


def editor_validate(path: str, writer: Writer) -> int:
    """Load an editor document and emit its lint diagnostics."""

    def operation() -> int:
        document, _text = _load_document(path)
        diagnostics = lint(document)
        errors = has_errors(diagnostics)
        diagnostic_payload = [diagnostic.to_dict() for diagnostic in diagnostics]
        payload: dict[str, Any] = {
            "ok": not errors,
            "document_id": document.id,
            "valid": not errors,
            "diagnostics": diagnostic_payload,
        }
        if errors:
            first_error = next(
                diagnostic
                for diagnostic in diagnostics
                if diagnostic.severity == "error"
            )
            payload["error"] = _error_payload(
                "EDITOR_VALIDATION_ERROR",
                f"Unable to validate {path}: {first_error.message}",
                {"path": str(path), "diagnostics": diagnostic_payload},
            )
        _emit(writer, payload)
        return EXIT_RUNTIME_ERROR if errors else EXIT_OK

    return _run(writer, "validate", path, operation)


def editor_compile(path: str, writer: Writer) -> int:
    """Load, lint, and compile an editor document."""

    def operation() -> int:
        document, _text = _load_document(path)
        payload = compile_document(document).to_dict()
        _emit(writer, payload)
        return EXIT_OK if payload["ok"] else EXIT_RUNTIME_ERROR

    return _run(writer, "compile", path, operation)


def editor_layout(path: str, out_path: str, writer: Writer) -> int:
    """Apply deterministic automatic layout and write the resulting document."""

    def operation() -> int:
        document, _text = _load_document(path)
        result = layout_document(document)
        laid_out = apply_layout(document, result)
        payload = document_to_dict(laid_out)
        _write_json(out_path, payload)
        _emit(
            writer,
            {
                "ok": True,
                "document_id": laid_out.id,
                "output": str(Path(out_path)),
                "nodes": len(laid_out.nodes),
                "edges": len(laid_out.edges),
                "groups": len(laid_out.groups),
                "bounds": result.bounds.to_dict(),
                "layers": [list(layer) for layer in result.layers],
                "crossings": result.crossings,
            },
        )
        return EXIT_OK

    return _run(writer, "layout", path, operation)


def editor_export(path: str, format: str, writer: Writer) -> int:
    """Export an editor document to generic, n8n, or native JSON."""

    def operation() -> int:
        normalized = _normalize_format(format)
        document, _text = _load_document(path)
        _emit(writer, _EXPORTERS[normalized](document))
        return EXIT_OK

    return _run(writer, "export", path, operation)


def editor_import(path: str, format: str, out_path: str, writer: Writer) -> int:
    """Import a generic, n8n, or native payload and write an editor document."""

    def operation() -> int:
        normalized = _normalize_format(format)
        source_path = Path(path)
        text = source_path.read_text(encoding="utf-8")
        payload = json.loads(text)
        if not isinstance(payload, Mapping):
            raise EditorSerializationError("import payload must be a JSON object")
        result = _IMPORTERS[normalized](payload)
        document_payload = document_to_dict(result.document)
        _write_json(out_path, document_payload)
        _emit(
            writer,
            {
                "ok": True,
                "format": normalized,
                "document_id": result.document.id,
                "output": str(Path(out_path)),
                "nodes": len(result.document.nodes),
                "edges": len(result.document.edges),
                "groups": len(result.document.groups),
                "warnings": list(result.warnings),
                "stripped_fields": list(result.stripped_fields),
            },
        )
        return EXIT_OK

    return _run(writer, "import", path, operation)


def editor_stats(path: str, writer: Writer) -> int:
    """Emit node, edge, group counts and document bounds for an editor document."""

    def operation() -> int:
        document, _text = _load_document(path)
        _emit(writer, _stats_payload(document))
        return EXIT_OK

    return _run(writer, "read", path, operation)


__all__ = [
    "EXIT_INPUT_ERROR",
    "EXIT_OK",
    "EXIT_RUNTIME_ERROR",
    "editor_compile",
    "editor_export",
    "editor_import",
    "editor_layout",
    "editor_stats",
    "editor_validate",
]

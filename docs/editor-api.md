# Editor API

`flowforge.editor_api` exposes `EditorService` and a stdlib-only WSGI app via
`make_editor_app(service)`. Successful responses are JSON; errors use
`{"error": {"code": "...", "message": "...", "details": {...}}}`.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/editor/documents` | Create a document (`201`). |
| GET | `/editor/documents` | List documents; query `search`, `limit`, `offset`. |
| GET | `/editor/documents/{id}` | Fetch one document. |
| PUT | `/editor/documents/{id}` | Replace a document; supports `If-Match`. |
| DELETE | `/editor/documents/{id}` | Delete a document; supports `If-Match`. |
| POST | `/editor/documents/{id}/operations` | Atomically apply an operation list. |
| POST | `/editor/documents/{id}/undo` | Undo the last change in document history. |
| POST | `/editor/documents/{id}/redo` | Redo the next change in document history. |
| POST | `/editor/documents/{id}/layout` | Apply automatic layout and persist positions. |
| POST | `/editor/documents/{id}/compile` | Return a compilation summary and diagnostics. |
| POST | `/editor/documents/{id}/lint` | Return `{"ok": bool, "diagnostics": [...]}`. |
| POST | `/editor/documents/{id}/duplicate` | Create a copy (`201`). |
| GET | `/editor/documents/{id}/export?format=` | Export `native`, `generic`, or `n8n`. |
| POST | `/editor/import?format=` | Import and persist an interchange payload (same-id identical import is idempotent). |

## Concurrency

Single-document responses include `ETag: <version>`. Mutating document routes
accept `If-Match`; an omitted or `*` value is unconstrained. Quoted and weak
ETag values are accepted. Stale versions return `409` with
`VERSION_CONFLICT` and `expected_version` / `actual_version` details.

## Payloads

- `operations` accepts a JSON array or `{"operations": [...]}`. Operation
  mappings use the editor operation format (`type` plus operation fields).
- `layout` accepts `LayoutOptions` fields, `{"options": {...}}`, or an empty
  body for defaults.
- `import` auto-detects `native`, `generic`, and `n8n` when `format` is omitted.
  Native input without an interchange envelope is accepted as a raw document.
- Unsupported formats and invalid document/operation data return `422`;
  malformed JSON, query values, or `If-Match` headers return `400`.

## Error statuses

- `400` malformed HTTP input
- `404` unknown document or route
- `409` version conflict, duplicate id, or empty undo/redo history
- `422` validation, serialization, layout, or operation failure

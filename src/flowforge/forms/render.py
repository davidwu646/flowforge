"""Dependency-free accessible HTML rendering and JSON Schema export."""

from __future__ import annotations

import html
import json
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

from .errors import FieldError
from .schema import FieldType, FormField, FormSchema

_INLINE_CSS = (
    ".ff-form{display:grid;gap:1rem;max-width:48rem}"
    ".ff-field{display:grid;gap:.35rem}"
    ".ff-label{font-weight:600}"
    ".ff-required{color:#b42318}"
    ".ff-help{color:#475467;font-size:.875rem}"
    ".ff-error{color:#b42318;font-size:.875rem}"
    ".ff-options{display:flex;flex-wrap:wrap;gap:.75rem}"
    ".ff-table{border-collapse:collapse;width:100%}"
    ".ff-table th,.ff-table td{border:1px solid #d0d5dd;padding:.5rem;text-align:left}"
)


def _escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def _dom_id(schema: FormSchema, field: FormField) -> str:
    return f"ff-{schema.id}-{field.name}"


def _display_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return ", ".join(_display_value(item) for item in value)
    if isinstance(value, Mapping):
        return ", ".join(f"{key}: {_display_value(item)}" for key, item in value.items())
    return str(value)


def _error_map(errors: Sequence[FieldError] | Mapping[str, Any] | None) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    if errors is None:
        return result
    if isinstance(errors, Mapping):
        for field, messages in errors.items():
            if isinstance(messages, str):
                result[str(field)] = [messages]
            elif isinstance(messages, Sequence):
                result[str(field)] = [str(message) for message in messages]
            else:
                result[str(field)] = [str(messages)]
        return result
    for error in errors:
        if isinstance(error, FieldError):
            result.setdefault(error.field, []).append(error.message)
        elif isinstance(error, Mapping):
            result.setdefault(str(error.get("field", "")), []).append(str(error.get("message", "")))
        else:
            result.setdefault("", []).append(str(error))
    return result


def _described_by(
    field: FormField,
    dom_id: str,
    errors: Mapping[str, list[str]],
) -> str | None:
    identifiers: list[str] = []
    if field.help_text:
        identifiers.append(f"{dom_id}-help")
    if errors.get(field.name):
        identifiers.append(f"{dom_id}-error")
    return " ".join(identifiers) or None


def _render_errors(
    field: FormField,
    dom_id: str,
    errors: Mapping[str, list[str]],
) -> str:
    messages = errors.get(field.name, [])
    if not messages:
        return ""
    items = "".join(f"<li>{_escape(message)}</li>" for message in messages)
    return (
        f'<div class="ff-error" id="{_escape(dom_id)}-error" role="alert">'
        f"<ul>{items}</ul></div>"
    )


def _selected_values(value: Any, field: FormField) -> set[str]:
    if value is None:
        return set()
    if field.type is FieldType.MULTISELECT:
        if isinstance(value, (list, tuple, set, frozenset)):
            return {str(item) for item in value}
        return {str(value)}
    return {str(value)}


def _control(
    field: FormField,
    value: Any,
    dom_id: str,
    described_by: str | None,
    errors: Mapping[str, list[str]],
) -> str:
    common = [f'id="{_escape(dom_id)}"', f'name="{_escape(field.name)}"']
    if described_by:
        common.append(f'aria-describedby="{_escape(described_by)}"')
    if errors.get(field.name):
        common.append('aria-invalid="true"')
    if field.required:
        common.append("required")
    attrs = " ".join(common)
    placeholder = f' placeholder="{_escape(field.placeholder)}"' if field.placeholder else ""
    kind = field.type
    if kind is FieldType.TEXTAREA:
        return f'<textarea {attrs}{placeholder}>{_escape("" if value is None else value)}</textarea>'
    if kind is FieldType.SELECT:
        selected = _selected_values(value, field)
        options = []
        if not field.required and not selected:
            options.append('<option value="">-- Select --</option>')
        for option in field.options:
            mark = " selected" if option in selected else ""
            options.append(f'<option value="{_escape(option)}"{mark}>{_escape(option)}</option>')
        return f'<select {attrs}>' + "".join(options) + "</select>"
    if kind is FieldType.MULTISELECT:
        selected = _selected_values(value, field)
        checks = []
        for index, option in enumerate(field.options):
            option_id = f"{dom_id}-{index}"
            checked = " checked" if option in selected else ""
            checks.append(
                f'<label for="{_escape(option_id)}">'
                f'<input type="checkbox" id="{_escape(option_id)}" name="{_escape(field.name)}" '
                f'value="{_escape(option)}"{checked}> {_escape(option)}</label>'
            )
        return '<div class="ff-options">' + "".join(checks) + "</div>"
    if kind is FieldType.BOOLEAN:
        checked = " checked" if bool(value) else ""
        return (
            f'<input type="checkbox" {attrs} value="true"{checked}>'
        )
    input_type = {
        FieldType.TEXT: "text",
        FieldType.NUMBER: "number",
        FieldType.INTEGER: "number",
        FieldType.DATE: "date",
        FieldType.DATETIME: "datetime-local",
        FieldType.EMAIL: "email",
        FieldType.URL: "url",
        FieldType.HIDDEN: "hidden",
        FieldType.FILE_REF: "text",
        FieldType.RATING: "number",
    }.get(kind, "text")
    extra = ""
    if kind is FieldType.INTEGER:
        extra += ' step="1"'
    if kind is FieldType.NUMBER:
        extra += ' step="any"'
    if kind is FieldType.RATING:
        extra += ' min="0" max="5" step="1"'
    if kind is FieldType.FILE_REF:
        extra += ' data-field-type="file_ref"'
    if kind is FieldType.HIDDEN:
        extra += " hidden"
    value_attr = "" if value is None else f' value="{_escape(_display_value(value))}"'
    return f'<input type="{input_type}" {attrs}{extra}{placeholder}{value_attr}>'


def render_form_html(
    schema: FormSchema,
    values: Mapping[str, Any] | None = None,
    errors: Sequence[FieldError] | Mapping[str, Any] | None = None,
    action: str = "#",
    csrf_token: str | None = None,
    *,
    method: str = "post",
    include_css: bool = True,
) -> str:
    """Render a complete accessible HTML form with inline CSS hooks."""

    if not isinstance(schema, FormSchema):
        raise TypeError("schema must be a FormSchema")
    current = dict(values or {})
    error_map = _error_map(errors)
    for field in schema.fields:
        if field.computed is not None or field.name in current:
            continue
        if field.default is not None:
            current[field.name] = field.default
    for field in schema.fields:
        if field.computed is None:
            continue
        try:
            computed = schema.evaluate_computed(current)
            current[field.name] = computed.get(field.name)
        except Exception:
            pass
    parts = [
        f'<form class="ff-form" id="ff-{_escape(schema.id)}" method="{_escape(method.lower())}" '
        f'action="{_escape(action)}" novalidate>',
        f"<h2>{_escape(schema.title)}</h2>",
    ]
    if include_css:
        parts.append(f"<style>{_INLINE_CSS}</style>")
    if csrf_token is not None:
        parts.append(
            f'<input type="hidden" name="csrf_token" value="{_escape(csrf_token)}">'
        )
    for field in schema.fields:
        if not field.is_visible(current):
            continue
        dom_id = _dom_id(schema, field)
        described_by = _described_by(field, dom_id, error_map)
        control = _control(field, current.get(field.name), dom_id, described_by, error_map)
        marker = '<span class="ff-required" aria-hidden="true">*</span>' if field.required else ""
        label = (
            f'<label class="ff-label" for="{_escape(dom_id)}">{_escape(field.label)} {marker}</label>'
        )
        if field.type is FieldType.MULTISELECT:
            label = f'<span class="ff-label">{_escape(field.label)} {marker}</span>'
        if field.type is FieldType.HIDDEN:
            parts.append(control)
            continue
        help_html = (
            f'<div class="ff-help" id="{_escape(dom_id)}-help">{_escape(field.help_text)}</div>'
            if field.help_text
            else ""
        )
        parts.extend(
            [
                f'<div class="ff-field" data-field="{_escape(field.name)}">',
                label,
                control,
                help_html,
                _render_errors(field, dom_id, error_map),
                "</div>",
            ]
        )
    parts.append('<button type="submit">Submit</button>')
    parts.append("</form>")
    return "\n".join(part for part in parts if part)


def render_submission_summary(schema: FormSchema, values: Mapping[str, Any]) -> str:
    """Render a read-only escaped table of submitted field values."""

    if not isinstance(schema, FormSchema):
        raise TypeError("schema must be a FormSchema")
    if not isinstance(values, Mapping):
        raise TypeError("values must be a mapping")
    rows = []
    for field in schema.fields:
        value = values.get(field.name)
        rows.append(
            f'<tr data-field="{_escape(field.name)}"><th scope="row">{_escape(field.label)}</th>'
            f"<td>{_escape(_display_value(value))}</td></tr>"
        )
    return (
        f'<table class="ff-table" data-form="{_escape(schema.id)}">'
        f"<caption>{_escape(schema.title)} submission</caption>"
        "<tbody>" + "".join(rows) + "</tbody></table>"
    )


def _json_schema_type(field: FormField) -> dict[str, Any]:
    kind = field.type
    if kind in {FieldType.TEXT, FieldType.TEXTAREA, FieldType.EMAIL, FieldType.URL, FieldType.HIDDEN, FieldType.FILE_REF}:
        schema: dict[str, Any] = {"type": "string"}
        if kind is FieldType.EMAIL:
            schema["format"] = "email"
        if kind is FieldType.URL:
            schema["format"] = "uri"
        if kind is FieldType.DATE:
            schema["format"] = "date"
        if kind is FieldType.DATETIME:
            schema["format"] = "date-time"
        if kind is FieldType.FILE_REF:
            schema = {
                "type": "object",
                "required": ["id"],
                "properties": {"id": {"type": "string"}},
            }
        return schema
    if kind is FieldType.INTEGER:
        return {"type": "integer"}
    if kind is FieldType.RATING:
        return {"type": "integer"}
    if kind is FieldType.NUMBER:
        return {"type": "number"}
    if kind is FieldType.BOOLEAN:
        return {"type": "boolean"}
    if kind is FieldType.SELECT:
        return {"type": "string", "enum": list(field.options)}
    if kind is FieldType.MULTISELECT:
        return {"type": "array", "items": {"type": "string", "enum": list(field.options)}, "uniqueItems": True}
    if kind is FieldType.DATE:
        return {"type": "string", "format": "date"}
    if kind is FieldType.DATETIME:
        return {"type": "string", "format": "date-time"}
    return {"type": "string"}


def to_json_schema(schema: FormSchema) -> dict[str, Any]:
    """Export a form schema as a JSON Schema draft 2020-12 object."""

    if not isinstance(schema, FormSchema):
        raise TypeError("schema must be a FormSchema")
    properties: dict[str, Any] = {}
    required: list[str] = []
    for field in schema.fields:
        definition = _json_schema_type(field)
        definition["title"] = field.label
        if field.help_text:
            definition["description"] = field.help_text
        if field.default is not None:
            default = field.default
            if isinstance(default, (date, datetime)):
                default = default.isoformat()
            elif isinstance(default, tuple):
                default = list(default)
            definition["default"] = default
        if field.computed is not None:
            definition["readOnly"] = True
        if field.visible_when is not None:
            definition["x-visible-when"] = field.visible_when.to_dict()
        validators = field.validators
        if field.type in {FieldType.TEXT, FieldType.TEXTAREA, FieldType.EMAIL, FieldType.URL}:
            if "min_length" in validators:
                definition["minLength"] = validators["min_length"]
            if "max_length" in validators:
                definition["maxLength"] = validators["max_length"]
            if "pattern" in validators:
                definition["pattern"] = validators["pattern"]
        if field.type in {FieldType.NUMBER, FieldType.INTEGER, FieldType.RATING}:
            if "min_value" in validators:
                definition["minimum"] = validators["min_value"]
            if "max_value" in validators:
                definition["maximum"] = validators["max_value"]
            if field.type is FieldType.RATING:
                definition.setdefault("minimum", 0)
                definition.setdefault("maximum", 5)
        if field.type is FieldType.MULTISELECT:
            if "min_items" in validators:
                definition["minItems"] = validators["min_items"]
            if "max_items" in validators:
                definition["maxItems"] = validators["max_items"]
        if field.type is FieldType.FILE_REF:
            definition["properties"] = {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "url": {"type": "string"},
                "size": {"type": "integer", "minimum": 0},
                "content_type": {"type": "string"},
                "checksum": {"type": "string"},
            }
        properties[field.name] = definition
        if field.required and field.computed is None and field.default is None:
            required.append(field.name)
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"urn:flowforge:form:{schema.id}:v{schema.version}",
        "title": schema.title,
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": schema.unknown_field_policy.value == "ignore",
        "x-form-id": schema.id,
        "x-form-version": schema.version,
    }


def to_json_schema_text(schema: FormSchema, *, indent: int | None = 2) -> str:
    """Serialize :func:`to_json_schema` with deterministic key ordering."""

    return json.dumps(to_json_schema(schema), sort_keys=True, indent=indent)


__all__ = [
    "render_form_html",
    "render_submission_summary",
    "to_json_schema",
    "to_json_schema_text",
]

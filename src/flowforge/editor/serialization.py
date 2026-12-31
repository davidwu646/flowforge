"""JSON serialization, compatibility parsing, and content hashing for editor documents."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, NoReturn, cast

from ._core import (
    MISSING,
    format_timestamp,
    join_path,
    normalize_timestamp,
    parse_finite_number,
    thaw_json,
)
from .document import (
    DEFAULT_GROUP_COLOR,
    DEFAULT_NODE_SIZE,
    DEFAULT_SOURCE_PORT,
    DEFAULT_TARGET_PORT,
    EditorDocument,
    EditorEdge,
    EditorGroup,
    EditorNode,
    EditorPort,
)
from .errors import EditorSerializationError, EditorValidationError
from .geometry import Point, Size, Viewport

SCHEMA_VERSION = 1


def _mapping(value: object, *, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise EditorSerializationError(
            "expected a mapping",
            path=path,
            details={"value_type": type(value).__name__},
        )
    for key in value:
        if not isinstance(key, str):
            raise EditorSerializationError(
                "mapping keys must be strings",
                path=path,
                details={"key_type": type(key).__name__},
            )
    return cast(Mapping[str, Any], value)


def _sequence(value: object, *, path: str) -> Sequence[Any]:
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(
        value, Sequence
    ):
        raise EditorSerializationError(
            "expected a sequence",
            path=path,
            details={"value_type": type(value).__name__},
        )
    return value


def _required(payload: Mapping[str, Any], key: str, *, path: str) -> Any:
    if key not in payload:
        raise EditorSerializationError(
            "missing required field",
            path=join_path(path, key),
            details={"field": key},
        )
    return payload[key]


def _string(value: object, *, path: str, non_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise EditorSerializationError(
            "expected a string",
            path=path,
            details={"value_type": type(value).__name__},
        )
    if non_empty and not value.strip():
        raise EditorSerializationError("expected a non-empty string", path=path)
    return value


def _boolean(value: object, *, path: str) -> bool:
    if not isinstance(value, bool):
        raise EditorSerializationError(
            "expected a boolean",
            path=path,
            details={"value_type": type(value).__name__},
        )
    return value


def _integer(value: object, *, path: str, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EditorSerializationError(
            "expected an integer",
            path=path,
            details={"value_type": type(value).__name__},
        )
    if minimum is not None and value < minimum:
        raise EditorSerializationError(
            f"expected an integer greater than or equal to {minimum}", path=path
        )
    return value


def _optional_string(
    payload: Mapping[str, Any], key: str, default: str, *, path: str
) -> str:
    if key not in payload:
        return default
    return _string(payload[key], path=join_path(path, key))


def _optional_boolean(
    payload: Mapping[str, Any], key: str, default: bool, *, path: str
) -> bool:
    if key not in payload:
        return default
    return _boolean(payload[key], path=join_path(path, key))


def _parse_json_value(
    value: object,
    *,
    path: str,
    active: set[int] | None = None,
) -> Any:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise EditorSerializationError(
                "expected a finite number", path=path, details={"value": repr(value)}
            )
        return value
    seen = active if active is not None else set()
    if isinstance(value, Mapping):
        marker = id(value)
        if marker in seen:
            raise EditorSerializationError("circular reference", path=path)
        seen.add(marker)
        try:
            result: dict[str, Any] = {}
            for key, nested in value.items():
                if not isinstance(key, str):
                    raise EditorSerializationError(
                        "mapping keys must be strings",
                        path=path,
                        details={"key_type": type(key).__name__},
                    )
                result[key] = _parse_json_value(
                    nested, path=join_path(path, key), active=seen
                )
            return result
        finally:
            seen.remove(marker)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        marker = id(value)
        if marker in seen:
            raise EditorSerializationError("circular reference", path=path)
        seen.add(marker)
        try:
            return [
                _parse_json_value(nested, path=join_path(path, index), active=seen)
                for index, nested in enumerate(value)
            ]
        finally:
            seen.remove(marker)
    raise EditorSerializationError(
        f"unsupported value type {type(value).__name__}",
        path=path,
        details={"value_type": type(value).__name__},
    )


def _parse_json_object(value: object, *, path: str) -> dict[str, Any]:
    _mapping(value, path=path)
    return cast(dict[str, Any], _parse_json_value(value, path=path))


def _parse_timestamp(value: object, *, path: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, (str, datetime)):
        raise EditorSerializationError(
            "expected an ISO-8601 timestamp string or datetime",
            path=path,
            details={"value_type": type(value).__name__},
        )
    try:
        return normalize_timestamp(value, field_name=path)
    except EditorValidationError as exc:
        raise EditorSerializationError(
            "expected a valid ISO-8601 timestamp",
            path=path,
            details={"value": value if isinstance(value, str) else repr(value)},
        ) from exc


def _parse_point(value: object, *, path: str) -> Point:
    payload = _mapping(value, path=path)
    x = parse_finite_number(payload.get("x", MISSING), path=join_path(path, "x"))
    y = parse_finite_number(payload.get("y", MISSING), path=join_path(path, "y"))
    return Point(x=x, y=y)


def _parse_size(value: object, *, path: str) -> Size:
    payload = _mapping(value, path=path)
    width = parse_finite_number(
        payload.get("width", MISSING),
        path=join_path(path, "width"),
        non_negative=True,
    )
    height = parse_finite_number(
        payload.get("height", MISSING),
        path=join_path(path, "height"),
        non_negative=True,
    )
    return Size(width=width, height=height)


def _parse_viewport(value: object, *, path: str) -> Viewport:
    payload = _mapping(value, path=path)
    raw_pan = payload.get("pan", MISSING)
    pan = Point() if raw_pan is MISSING else _parse_point(raw_pan, path=join_path(path, "pan"))
    zoom = 1.0 if "zoom" not in payload else parse_finite_number(
        payload["zoom"], path=join_path(path, "zoom"), positive=True
    )
    width = 0.0 if "width" not in payload else parse_finite_number(
        payload["width"], path=join_path(path, "width"), non_negative=True
    )
    height = 0.0 if "height" not in payload else parse_finite_number(
        payload["height"], path=join_path(path, "height"), non_negative=True
    )
    return Viewport(pan=pan, zoom=zoom, width=width, height=height)


def _parse_port(value: object, *, path: str) -> EditorPort:
    if isinstance(value, str):
        return EditorPort(id=_string(value, path=path, non_empty=True))
    payload = _mapping(value, path=path)
    port_id = _string(
        _required(payload, "id", path=path),
        path=join_path(path, "id"),
        non_empty=True,
    )
    label = _optional_string(payload, "label", "", path=path)
    if "type" not in payload:
        port_type = "any"
    else:
        port_type = _string(payload["type"], path=join_path(path, "type"), non_empty=True)
    required = _optional_boolean(payload, "required", False, path=path)
    return EditorPort(id=port_id, label=label, type=port_type, required=required)


def _parse_ports(value: object, *, path: str) -> tuple[EditorPort, ...]:
    items = _sequence(value, path=path)
    return tuple(
        _parse_port(item, path=join_path(path, index))
        for index, item in enumerate(items)
    )


def _parse_node(value: object, *, path: str) -> EditorNode:
    payload = _mapping(value, path=path)
    node_id = _string(
        _required(payload, "id", path=path),
        path=join_path(path, "id"),
        non_empty=True,
    )
    node_type = _string(
        _required(payload, "type", path=path),
        path=join_path(path, "type"),
        non_empty=True,
    )
    label = _optional_string(payload, "label", "", path=path)
    position = Point() if "position" not in payload else _parse_point(
        payload["position"], path=join_path(path, "position")
    )
    size = DEFAULT_NODE_SIZE if "size" not in payload else _parse_size(
        payload["size"], path=join_path(path, "size")
    )
    config = {} if "config" not in payload else _parse_json_object(
        payload["config"], path=join_path(path, "config")
    )
    inputs = () if "inputs" not in payload else _parse_ports(
        payload["inputs"], path=join_path(path, "inputs")
    )
    outputs = () if "outputs" not in payload else _parse_ports(
        payload["outputs"], path=join_path(path, "outputs")
    )
    disabled = _optional_boolean(payload, "disabled", False, path=path)
    notes = _optional_string(payload, "notes", "", path=path)
    return EditorNode(
        id=node_id,
        type=node_type,
        label=label,
        position=position,
        size=size,
        config=config,
        inputs=inputs,
        outputs=outputs,
        disabled=disabled,
        notes=notes,
    )


def _parse_edge(value: object, *, path: str) -> EditorEdge:
    payload = _mapping(value, path=path)
    edge_id = _string(
        _required(payload, "id", path=path),
        path=join_path(path, "id"),
        non_empty=True,
    )
    source = _string(
        _required(payload, "source", path=path),
        path=join_path(path, "source"),
        non_empty=True,
    )
    target = _string(
        _required(payload, "target", path=path),
        path=join_path(path, "target"),
        non_empty=True,
    )
    source_port = (
        DEFAULT_SOURCE_PORT
        if "source_port" not in payload
        else _string(
            payload["source_port"], path=join_path(path, "source_port"), non_empty=True
        )
    )
    target_port = (
        DEFAULT_TARGET_PORT
        if "target_port" not in payload
        else _string(
            payload["target_port"], path=join_path(path, "target_port"), non_empty=True
        )
    )
    label = _optional_string(payload, "label", "", path=path)
    raw_condition = payload.get("condition", None)
    condition = None if raw_condition is None else _string(
        raw_condition, path=join_path(path, "condition")
    )
    return EditorEdge(
        id=edge_id,
        source=source,
        target=target,
        source_port=source_port,
        target_port=target_port,
        label=label,
        condition=condition,
    )


def _parse_group(value: object, *, path: str) -> EditorGroup:
    payload = _mapping(value, path=path)
    group_id = _string(
        _required(payload, "id", path=path),
        path=join_path(path, "id"),
        non_empty=True,
    )
    label = _optional_string(payload, "label", "", path=path)
    raw_node_ids = payload.get("node_ids", MISSING)
    if raw_node_ids is MISSING:
        node_ids: tuple[str, ...] = ()
    else:
        items = _sequence(raw_node_ids, path=join_path(path, "node_ids"))
        node_ids = tuple(
            _string(
                item,
                path=join_path(join_path(path, "node_ids"), index),
                non_empty=True,
            )
            for index, item in enumerate(items)
        )
    color = _optional_string(payload, "color", DEFAULT_GROUP_COLOR, path=path)
    collapsed = _optional_boolean(payload, "collapsed", False, path=path)
    return EditorGroup(
        id=group_id,
        label=label,
        node_ids=node_ids,
        color=color,
        collapsed=collapsed,
    )


def document_from_dict(data: Mapping[str, Any]) -> EditorDocument:
    """Validate and deserialize an editor document, ignoring unknown fields."""

    payload = _mapping(data, path="$")
    if "schema_version" in payload:
        schema_version = _integer(
            payload["schema_version"], path="schema_version", minimum=1
        )
        if schema_version != SCHEMA_VERSION:
            raise EditorSerializationError(
                f"unsupported schema_version {schema_version}; expected {SCHEMA_VERSION}",
                path="schema_version",
                details={
                    "schema_version": schema_version,
                    "supported": SCHEMA_VERSION,
                },
            )
    document_id = _string(
        _required(payload, "id", path=""), path="id", non_empty=True
    )
    name = _optional_string(payload, "name", "", path="")
    version = (
        1
        if "version" not in payload
        else _integer(payload["version"], path="version", minimum=1)
    )
    raw_nodes = payload.get("nodes", MISSING)
    if raw_nodes is MISSING:
        nodes: tuple[EditorNode, ...] = ()
    else:
        nodes = tuple(
            _parse_node(item, path=join_path("nodes", index))
            for index, item in enumerate(_sequence(raw_nodes, path="nodes"))
        )
    raw_edges = payload.get("edges", MISSING)
    if raw_edges is MISSING:
        edges: tuple[EditorEdge, ...] = ()
    else:
        edges = tuple(
            _parse_edge(item, path=join_path("edges", index))
            for index, item in enumerate(_sequence(raw_edges, path="edges"))
        )
    raw_groups = payload.get("groups", MISSING)
    if raw_groups is MISSING:
        groups: tuple[EditorGroup, ...] = ()
    else:
        groups = tuple(
            _parse_group(item, path=join_path("groups", index))
            for index, item in enumerate(_sequence(raw_groups, path="groups"))
        )
    viewport = (
        Viewport()
        if "viewport" not in payload
        else _parse_viewport(payload["viewport"], path="viewport")
    )
    metadata = (
        {}
        if "metadata" not in payload
        else _parse_json_object(payload["metadata"], path="metadata")
    )
    created = None if "created" not in payload else _parse_timestamp(
        payload["created"], path="created"
    )
    updated = None if "updated" not in payload else _parse_timestamp(
        payload["updated"], path="updated"
    )
    return EditorDocument(
        id=document_id,
        name=name,
        version=version,
        nodes=nodes,
        edges=edges,
        groups=groups,
        viewport=viewport,
        metadata=metadata,
        created=created,
        updated=updated,
    )


def _port_to_dict(port: EditorPort) -> dict[str, Any]:
    return {
        "id": port.id,
        "label": port.label,
        "type": port.type,
        "required": port.required,
    }


def _node_to_dict(node: EditorNode) -> dict[str, Any]:
    return {
        "id": node.id,
        "type": node.type,
        "label": node.label,
        "position": node.position.to_dict(),
        "size": node.size.to_dict(),
        "config": thaw_json(node.config),
        "inputs": [_port_to_dict(port) for port in node.inputs],
        "outputs": [_port_to_dict(port) for port in node.outputs],
        "disabled": node.disabled,
        "notes": node.notes,
    }


def _edge_to_dict(edge: EditorEdge) -> dict[str, Any]:
    return {
        "id": edge.id,
        "source": edge.source,
        "source_port": edge.source_port,
        "target": edge.target,
        "target_port": edge.target_port,
        "label": edge.label,
        "condition": edge.condition,
    }


def _group_to_dict(group: EditorGroup) -> dict[str, Any]:
    return {
        "id": group.id,
        "label": group.label,
        "node_ids": list(group.node_ids),
        "color": group.color,
        "collapsed": group.collapsed,
    }


def _timestamp_to_dict(value: object, *, path: str) -> str:
    if not isinstance(value, datetime):
        raise EditorSerializationError(
            "timestamp must be a datetime", path=path, details={"value_type": type(value).__name__}
        )
    return format_timestamp(value)


def document_to_dict(document: EditorDocument) -> dict[str, Any]:
    """Serialize an editor document to a fresh JSON-compatible dictionary."""

    if not isinstance(document, EditorDocument):
        raise EditorSerializationError(
            "expected an EditorDocument",
            path="$",
            details={"value_type": type(document).__name__},
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "id": document.id,
        "name": document.name,
        "version": document.version,
        "nodes": [_node_to_dict(node) for node in document.nodes],
        "edges": [_edge_to_dict(edge) for edge in document.edges],
        "groups": [_group_to_dict(group) for group in document.groups],
        "viewport": document.viewport.to_dict(),
        "metadata": thaw_json(document.metadata),
        "created": _timestamp_to_dict(document.created, path="created"),
        "updated": _timestamp_to_dict(document.updated, path="updated"),
    }


def dumps(document: EditorDocument) -> str:
    """Serialize an editor document with deterministic key ordering and UTF-8 text."""

    payload = document_to_dict(document)
    try:
        return json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise EditorSerializationError(
            "document cannot be encoded as JSON", path="$"
        ) from exc


def _reject_json_constant(token: str) -> NoReturn:
    raise ValueError(f"invalid JSON constant {token!r}")


def loads(text: str | bytes | bytearray) -> EditorDocument:
    """Parse a JSON editor document with strict UTF-8 and finite-number checks."""

    if isinstance(text, (bytes, bytearray)):
        try:
            source = bytes(text).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise EditorSerializationError(
                "JSON input must be valid UTF-8", path="$"
            ) from exc
    elif isinstance(text, str):
        source = text
    else:
        raise EditorSerializationError(
            "JSON input must be a string or bytes",
            path="$",
            details={"value_type": type(text).__name__},
        )
    try:
        payload = json.loads(source, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise EditorSerializationError(
            f"invalid JSON: {exc.msg}",
            path="$",
            details={"lineno": exc.lineno, "colno": exc.colno},
        ) from exc
    except ValueError as exc:
        raise EditorSerializationError(f"invalid JSON: {exc}", path="$") from exc
    return document_from_dict(payload)


def document_hash(document: EditorDocument | Mapping[str, Any]) -> str:
    """Return the SHA-256 digest of the document content.

    Runtime-only timestamps (``created`` and ``updated``) are excluded so the
    same document loaded or serialized at different times keeps a stable hash.
    """

    if isinstance(document, EditorDocument):
        payload: Any = document_to_dict(document)
    elif isinstance(document, Mapping):
        payload = _parse_json_value(document, path="$")
    else:
        raise EditorSerializationError(
            "expected an EditorDocument or mapping",
            path="$",
            details={"value_type": type(document).__name__},
        )
    if isinstance(payload, dict):
        payload = {key: value for key, value in payload.items() if key not in {"created", "updated"}}
    try:
        canonical = json.dumps(
            payload,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise EditorSerializationError(
            "document cannot be serialized as canonical JSON", path="$"
        ) from exc
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


__all__ = [
    "SCHEMA_VERSION",
    "document_from_dict",
    "document_hash",
    "document_to_dict",
    "dumps",
    "loads",
]

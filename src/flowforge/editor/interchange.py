"""Import and export helpers for native, generic, and n8n-style documents."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .document import DEFAULT_SOURCE_PORT, DEFAULT_TARGET_PORT, EditorDocument
from .errors import EditorSerializationError
from .serialization import SCHEMA_VERSION, document_from_dict, document_to_dict

NATIVE_FORMAT = "flowforge-editor"
GENERIC_FORMAT = "flowforge-generic"
N8N_FORMAT = "n8n"

_PASSTHROUGH_DOCUMENT_KEYS = (
    "id",
    "name",
    "version",
    "viewport",
    "metadata",
    "created",
    "updated",
    "groups",
)

_SENSITIVE_TERMS = (
    "credential",
    "password",
    "passwd",
    "secret",
    "apikey",
    "privatekey",
    "accesskey",
    "authorization",
    "cookie",
)

_EXACT_SENSITIVE_KEYS = {
    "auth",
    "bearer",
    "pwd",
    "sessionkey",
}

_N8N_TYPE_MAP = {
    "manualTrigger": "trigger",
    "scheduleTrigger": "schedule",
    "cron": "schedule",
    "start": "trigger",
    "webhook": "webhook",
    "respondToWebhook": "response",
    "httpRequest": "http",
    "code": "code",
    "function": "code",
    "functionItem": "code",
    "set": "transform",
    "moveBinaryData": "transform",
    "itemLists": "transform",
    "aggregate": "transform",
    "if": "condition",
    "filter": "condition",
    "switch": "switch",
    "merge": "merge",
    "wait": "delay",
    "splitInBatches": "batch",
    "executeWorkflow": "workflow",
    "executeCommand": "shell",
    "readWriteFile": "file",
    "noOp": "noop",
    "generic": "generic",
    "emailSend": "email",
    "sendEmail": "email",
    "slack": "slack",
    "postgres": "database",
    "mysql": "database",
    "mongodb": "database",
    "googleSheets": "sheet",
}

_N8N_ALIASES = {name.lower(): (name, flow_type) for name, flow_type in _N8N_TYPE_MAP.items()}
_FLOW_TO_N8N: dict[str, str] = {}
for _n8n_name, _flow_type in _N8N_TYPE_MAP.items():
    _FLOW_TO_N8N.setdefault(_flow_type.lower(), _n8n_name)


@dataclass(frozen=True, slots=True)
class ImportResult:
    """Result of importing a document from an interchange payload."""

    document: EditorDocument
    warnings: tuple[str, ...] = ()
    stripped_fields: tuple[str, ...] = ()


def _normalize_key(key: str) -> str:
    return "".join(character for character in key.lower() if character.isalnum())


def _is_sensitive_key(key: str) -> bool:
    normalized = _normalize_key(key)
    if not normalized:
        return False
    if normalized in _EXACT_SENSITIVE_KEYS:
        return True
    if any(term in normalized for term in _SENSITIVE_TERMS):
        return True
    return normalized.endswith("token") or normalized.endswith("auth")


def _sanitize_value(value: Any, path: str, stripped_fields: list[str]) -> Any:
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for raw_key, raw_value in value.items():
            key = str(raw_key)
            child_path = f"{path}.{key}" if path else key
            if _is_sensitive_key(key):
                stripped_fields.append(child_path)
                continue
            sanitized[key] = _sanitize_value(raw_value, child_path, stripped_fields)
        return sanitized
    if isinstance(value, list):
        return [
            _sanitize_value(item, f"{path}[{index}]", stripped_fields)
            for index, item in enumerate(value)
        ]
    if isinstance(value, tuple):
        return [
            _sanitize_value(item, f"{path}[{index}]", stripped_fields)
            for index, item in enumerate(value)
        ]
    return copy.deepcopy(value)


def _sanitize_document_dict(document_dict: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    sanitized = copy.deepcopy(dict(document_dict))
    stripped_fields: list[str] = []
    nodes = sanitized.get("nodes", [])
    if isinstance(nodes, list):
        for index, node in enumerate(nodes):
            if not isinstance(node, dict) or "config" not in node:
                continue
            node["config"] = _sanitize_value(
                node["config"],
                f"nodes[{index}].config",
                stripped_fields,
            )
    return sanitized, stripped_fields


def _payload_stripped_fields(data: Mapping[str, Any]) -> list[str]:
    raw = data.get("stripped_fields", [])
    if not isinstance(raw, (list, tuple)):
        return []
    return [item for item in raw if isinstance(item, str) and item]


def _extend_unique(target: list[str], values: Sequence[str]) -> list[str]:
    seen = set(target)
    for value in values:
        if value not in seen:
            target.append(value)
            seen.add(value)
    return target


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise EditorSerializationError(f"document is not JSON serializable: {exc}") from exc


def _checksum(document_dict: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(document_dict).encode("utf-8")).hexdigest()


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _load_mapping_payload(data: Any, *, source: str) -> Mapping[str, Any]:
    if isinstance(data, Mapping):
        return data
    if isinstance(data, (str, bytes, bytearray)):
        try:
            decoded = json.loads(data)
        except (TypeError, ValueError) as exc:
            raise EditorSerializationError(f"{source} payload is not valid JSON") from exc
        if isinstance(decoded, Mapping):
            return decoded
    raise EditorSerializationError(f"{source} payload must be a mapping")


def _require_sequence(payload: Mapping[str, Any], key: str, *, source: str) -> Sequence[Any]:
    value = payload.get(key, [])
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Sequence):
        raise EditorSerializationError(f"{source} {key} must be a list")
    return value


def _require_non_empty_string(value: Any, *, path: str) -> str:
    if not isinstance(value, str) or not value:
        raise EditorSerializationError(f"{path} must be a non-empty string")
    return value


def _number(value: Any, *, path: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EditorSerializationError(f"{path} must be a number")
    return value


def _document_metadata(document_dict: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: copy.deepcopy(document_dict[key])
        for key in _PASSTHROUGH_DOCUMENT_KEYS
        if key in document_dict
    }


def _port_index(ports: Any, port_id: str) -> int:
    if isinstance(ports, list):
        for index, port in enumerate(ports):
            if isinstance(port, Mapping) and port.get("id") == port_id:
                return index
    return 0


def _ensure_port(node_dict: dict[str, Any], field: str, port_id: str) -> None:
    ports = node_dict.get(field)
    if ports is None:
        ports = []
        node_dict[field] = ports
    elif not isinstance(ports, list):
        if isinstance(ports, tuple):
            ports = list(ports)
            node_dict[field] = ports
        else:
            return
    for port in ports:
        if isinstance(port, Mapping) and port.get("id") == port_id:
            return
    ports.append({"id": port_id})


def _unique_name(base: str, used: set[str]) -> str:
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base} ({suffix})"
        suffix += 1
    used.add(candidate)
    return candidate


def _unique_id(base: str, used: set[str]) -> str:
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}-{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _export_n8n_type(flow_type: str) -> str:
    if flow_type.startswith("n8n-nodes-base."):
        return flow_type
    normalized = flow_type.lower()
    if normalized in _FLOW_TO_N8N:
        return f"n8n-nodes-base.{_FLOW_TO_N8N[normalized]}"
    if normalized in _N8N_ALIASES:
        return f"n8n-nodes-base.{_N8N_ALIASES[normalized][0]}"
    return f"n8n-nodes-base.{flow_type}"


def _import_n8n_type(raw_type: str) -> tuple[str, bool]:
    suffix = raw_type.removeprefix("n8n-nodes-base.")
    alias = _N8N_ALIASES.get(suffix.lower())
    if alias is None:
        return "generic", False
    return alias[1], True


def export_native(document: EditorDocument) -> dict[str, Any]:
    """Export a document in the native checksum-protected envelope."""

    if not isinstance(document, EditorDocument):
        raise EditorSerializationError("export_native expects an EditorDocument")
    sanitized_document, stripped_fields = _sanitize_document_dict(document_to_dict(document))
    payload: dict[str, Any] = {
        "format": NATIVE_FORMAT,
        "schema_version": SCHEMA_VERSION,
        "exported_at": _utc_timestamp(),
        "document": sanitized_document,
        "stripped_fields": stripped_fields,
    }
    payload["checksum"] = _checksum(sanitized_document)
    return payload


def import_native(data: Mapping[str, Any] | str | bytes | bytearray) -> ImportResult:
    """Import a native envelope and verify its document checksum."""

    payload = _load_mapping_payload(data, source="native")
    if payload.get("format") != NATIVE_FORMAT:
        raise EditorSerializationError(
            f"unsupported native format: {payload.get('format')!r}"
        )
    document_payload = payload.get("document")
    if not isinstance(document_payload, Mapping):
        raise EditorSerializationError("native document must be a mapping")
    checksum = payload.get("checksum")
    if not isinstance(checksum, str) or not checksum:
        raise EditorSerializationError("native checksum is required")
    expected = _checksum(document_payload)
    provided = checksum.removeprefix("sha256:").strip().lower()
    if not hmac.compare_digest(expected, provided):
        raise EditorSerializationError("native document checksum mismatch")

    warnings: list[str] = []
    schema_version = payload.get("schema_version")
    if schema_version != SCHEMA_VERSION:
        warnings.append(
            f"schema version {schema_version!r} differs from supported version {SCHEMA_VERSION!r}"
        )
    sanitized_document, stripped_fields = _sanitize_document_dict(document_payload)
    _extend_unique(stripped_fields, _payload_stripped_fields(payload))
    document = document_from_dict(sanitized_document)
    return ImportResult(
        document=document,
        warnings=tuple(warnings),
        stripped_fields=tuple(stripped_fields),
    )


def export_generic(document: EditorDocument) -> dict[str, Any]:
    """Export a document using the portable generic graph format."""

    if not isinstance(document, EditorDocument):
        raise EditorSerializationError("export_generic expects an EditorDocument")
    sanitized_document, stripped_fields = _sanitize_document_dict(document_to_dict(document))
    nodes: list[dict[str, Any]] = []
    for node in sanitized_document.get("nodes", []):
        position = node.get("position", {})
        if not isinstance(position, Mapping):
            position = {}
        nodes.append(
            {
                "id": node["id"],
                "type": node["type"],
                "label": node.get("label", ""),
                "x": position.get("x", 0),
                "y": position.get("y", 0),
                "data": copy.deepcopy(node.get("config", {})),
            }
        )
    edges = [
        {
            "id": edge["id"],
            "source": edge["source"],
            "target": edge["target"],
            "source_port": edge.get("source_port", DEFAULT_SOURCE_PORT),
            "target_port": edge.get("target_port", DEFAULT_TARGET_PORT),
        }
        for edge in sanitized_document.get("edges", [])
    ]
    return {
        "format": GENERIC_FORMAT,
        "document": _document_metadata(sanitized_document),
        "nodes": nodes,
        "edges": edges,
        "stripped_fields": stripped_fields,
    }


def import_generic(data: Mapping[str, Any] | str | bytes | bytearray) -> ImportResult:
    """Import a generic graph payload into an EditorDocument."""

    payload = _load_mapping_payload(data, source="generic")
    warnings: list[str] = []
    stripped_fields = _payload_stripped_fields(payload)

    raw_document = payload.get("document", {})
    if raw_document is None:
        raw_document = {}
    if not isinstance(raw_document, Mapping):
        raise EditorSerializationError("generic document metadata must be a mapping")
    document_dict: dict[str, Any] = copy.deepcopy(dict(raw_document))
    for key in _PASSTHROUGH_DOCUMENT_KEYS:
        if key not in document_dict and key in payload:
            document_dict[key] = copy.deepcopy(payload[key])
    document_dict.setdefault("id", "generic-import")
    document_dict.setdefault("name", "")
    document_dict.setdefault("version", 1)

    nodes_payload = _require_sequence(payload, "nodes", source="generic")
    edges_payload = _require_sequence(payload, "edges", source="generic")
    nodes: list[dict[str, Any]] = []
    for index, raw_node in enumerate(nodes_payload):
        if not isinstance(raw_node, Mapping):
            raise EditorSerializationError(f"generic nodes[{index}] must be a mapping")
        node_id = _require_non_empty_string(
            raw_node.get("id"), path=f"generic nodes[{index}].id"
        )
        raw_type = raw_node.get("type")
        if raw_type is None or raw_type == "":
            node_type = "generic"
            warnings.append(f"node {node_id!r}: missing type; using generic")
        else:
            node_type = _require_non_empty_string(
                raw_type, path=f"generic nodes[{index}].type"
            )
        raw_data = raw_node.get("data", {})
        if not isinstance(raw_data, Mapping):
            raise EditorSerializationError(f"generic nodes[{index}].data must be a mapping")
        clean_data = _sanitize_value(
            raw_data,
            f"nodes[{index}].config",
            stripped_fields,
        )
        if "x" in raw_node and "y" in raw_node:
            x = _number(raw_node["x"], path=f"generic nodes[{index}].x")
            y = _number(raw_node["y"], path=f"generic nodes[{index}].y")
        else:
            raw_position = raw_node.get("position", {})
            if not isinstance(raw_position, Mapping):
                raw_position = {}
            x = _number(raw_position.get("x", 0), path=f"generic nodes[{index}].position.x")
            y = _number(raw_position.get("y", 0), path=f"generic nodes[{index}].position.y")
        node_dict: dict[str, Any] = {
            "id": node_id,
            "type": node_type,
            "label": raw_node.get("label", ""),
            "position": {"x": x, "y": y},
            "config": clean_data,
        }
        for optional_key in ("size", "inputs", "outputs", "disabled", "notes"):
            if optional_key in raw_node:
                node_dict[optional_key] = copy.deepcopy(raw_node[optional_key])
        nodes.append(node_dict)

    edges: list[dict[str, Any]] = []
    for index, raw_edge in enumerate(edges_payload):
        if not isinstance(raw_edge, Mapping):
            raise EditorSerializationError(f"generic edges[{index}] must be a mapping")
        edge_id = _require_non_empty_string(
            raw_edge.get("id"), path=f"generic edges[{index}].id"
        )
        source = _require_non_empty_string(
            raw_edge.get("source"), path=f"generic edges[{index}].source"
        )
        target = _require_non_empty_string(
            raw_edge.get("target"), path=f"generic edges[{index}].target"
        )
        source_port = raw_edge.get("source_port", DEFAULT_SOURCE_PORT)
        target_port = raw_edge.get("target_port", DEFAULT_TARGET_PORT)
        source_port = _require_non_empty_string(
            source_port, path=f"generic edges[{index}].source_port"
        )
        target_port = _require_non_empty_string(
            target_port, path=f"generic edges[{index}].target_port"
        )
        edge_dict: dict[str, Any] = {
            "id": edge_id,
            "source": source,
            "target": target,
            "source_port": source_port,
            "target_port": target_port,
        }
        for optional_key in ("label", "condition"):
            if optional_key in raw_edge:
                edge_dict[optional_key] = copy.deepcopy(raw_edge[optional_key])
        edges.append(edge_dict)

    document_dict["nodes"] = nodes
    document_dict["edges"] = edges
    document_dict.setdefault("groups", [])
    node_dicts = {str(node["id"]): node for node in nodes}
    for edge in edges:
        source_node = node_dicts.get(str(edge["source"]))
        target_node = node_dicts.get(str(edge["target"]))
        if source_node is not None:
            _ensure_port(source_node, "outputs", str(edge["source_port"]))
        if target_node is not None:
            _ensure_port(target_node, "inputs", str(edge["target_port"]))
    document = document_from_dict(document_dict)
    return ImportResult(
        document=document,
        warnings=tuple(warnings),
        stripped_fields=tuple(stripped_fields),
    )


def export_n8n(document: EditorDocument) -> dict[str, Any]:
    """Export a document in an n8n-style workflow payload."""

    if not isinstance(document, EditorDocument):
        raise EditorSerializationError("export_n8n expects an EditorDocument")
    sanitized_document, stripped_fields = _sanitize_document_dict(document_to_dict(document))
    used_names: set[str] = set()
    node_by_id: dict[str, Mapping[str, Any]] = {}
    name_by_id: dict[str, str] = {}
    n8n_nodes: list[dict[str, Any]] = []
    flowforge_nodes: dict[str, dict[str, Any]] = {}

    for node in sanitized_document.get("nodes", []):
        node_id = node["id"]
        base_name = str(node.get("label", "")).strip() or node_id
        name = _unique_name(base_name, used_names)
        node_by_id[node_id] = node
        name_by_id[node_id] = name
        position = node.get("position", {})
        if not isinstance(position, Mapping):
            position = {}
        n8n_nodes.append(
            {
                "name": name,
                "type": _export_n8n_type(node["type"]),
                "position": [position.get("x", 0), position.get("y", 0)],
                "parameters": copy.deepcopy(node.get("config", {})),
            }
        )
        flowforge_nodes[name] = copy.deepcopy(node)

    connections: dict[str, dict[str, list[list[dict[str, Any]]]]] = {}
    output_buckets: dict[str, dict[int, list[dict[str, Any]]]] = {}
    for edge in sanitized_document.get("edges", []):
        source_id = edge["source"]
        target_id = edge["target"]
        source_name = name_by_id[source_id]
        source_node = node_by_id[source_id]
        target_node = node_by_id[target_id]
        source_index = _port_index(
            source_node.get("outputs", []),
            edge.get("source_port", DEFAULT_SOURCE_PORT),
        )
        target_index = _port_index(
            target_node.get("inputs", []),
            edge.get("target_port", DEFAULT_TARGET_PORT),
        )
        output_buckets.setdefault(source_name, {}).setdefault(source_index, []).append(
            {
                "node": name_by_id[target_id],
                "type": "main",
                "index": target_index,
            }
        )
    for source_name in [node["name"] for node in n8n_nodes]:
        bucket = output_buckets.get(source_name)
        if bucket is None:
            continue
        source_index = next(
            node_id for node_id, name in name_by_id.items() if name == source_name
        )
        declared_outputs = len(node_by_id[source_index].get("outputs", []))
        main_length = max(max(bucket) + 1, declared_outputs, 1)
        main: list[list[dict[str, Any]]] = [[] for _ in range(main_length)]
        for output_index, targets in bucket.items():
            main[output_index] = targets
        connections[source_name] = {"main": main}

    flowforge_metadata = {
        "document": _document_metadata(sanitized_document),
        "nodes": flowforge_nodes,
        "edges": copy.deepcopy(sanitized_document.get("edges", [])),
    }
    return {
        "name": document.name or document.id,
        "nodes": n8n_nodes,
        "connections": connections,
        "stripped_fields": stripped_fields,
        "flowforge": flowforge_metadata,
    }


def _n8n_position(raw_position: Any, *, path: str) -> tuple[int | float, int | float]:
    if raw_position is None:
        return 0, 0
    if isinstance(raw_position, Mapping):
        x = _number(raw_position.get("x", 0), path=f"{path}.x")
        y = _number(raw_position.get("y", 0), path=f"{path}.y")
        return x, y
    if isinstance(raw_position, (str, bytes, bytearray)) or not isinstance(
        raw_position, Sequence
    ):
        raise EditorSerializationError(f"{path} must be [x, y]")
    if len(raw_position) != 2:
        raise EditorSerializationError(f"{path} must contain exactly two numbers")
    return (
        _number(raw_position[0], path=f"{path}[0]"),
        _number(raw_position[1], path=f"{path}[1]"),
    )


def import_n8n(data: Mapping[str, Any] | str | bytes | bytearray) -> ImportResult:
    """Import an n8n-style workflow payload into an EditorDocument."""

    payload = _load_mapping_payload(data, source="n8n")
    warnings: list[str] = []
    stripped_fields = _payload_stripped_fields(payload)

    flowforge_metadata = payload.get("flowforge", {})
    if not isinstance(flowforge_metadata, Mapping):
        flowforge_metadata = {}
    raw_document = flowforge_metadata.get("document", {})
    if not isinstance(raw_document, Mapping):
        raw_document = {}
    document_dict: dict[str, Any] = copy.deepcopy(dict(raw_document))
    document_dict.setdefault("id", "n8n-import")
    document_dict.setdefault("name", payload.get("name", ""))
    document_dict.setdefault("version", 1)

    original_nodes = flowforge_metadata.get("nodes", {})
    if not isinstance(original_nodes, Mapping):
        original_nodes = {}
    original_edges = flowforge_metadata.get("edges", [])
    if not isinstance(original_edges, list):
        original_edges = []

    nodes_payload = _require_sequence(payload, "nodes", source="n8n")
    name_to_id: dict[str, str] = {}
    used_ids: set[str] = set()
    nodes: list[dict[str, Any]] = []
    for index, raw_node in enumerate(nodes_payload):
        if not isinstance(raw_node, Mapping):
            raise EditorSerializationError(f"n8n nodes[{index}] must be a mapping")
        name = _require_non_empty_string(
            raw_node.get("name"), path=f"n8n nodes[{index}].name"
        )
        original = original_nodes.get(name, {})
        if not isinstance(original, Mapping):
            original = {}
        original_id = original.get("id")
        base_id = original_id if isinstance(original_id, str) and original_id else name
        if name in name_to_id:
            warnings.append(f"duplicate n8n node name {name!r}; renamed node id")
            node_id = _unique_id(base_id, used_ids)
        else:
            node_id = _unique_id(base_id, used_ids)
            name_to_id[name] = node_id

        original_type = original.get("type")
        if isinstance(original_type, str) and original_type:
            node_type = original_type
        else:
            raw_type = raw_node.get("type")
            if not isinstance(raw_type, str) or not raw_type:
                node_type = "generic"
                warnings.append(f"node {name!r}: missing type; using generic")
            else:
                node_type, known = _import_n8n_type(raw_type)
                if not known:
                    warnings.append(
                        f"node {name!r}: unknown n8n type {raw_type!r}; using generic"
                    )

        x, y = _n8n_position(
            raw_node.get("position"),
            path=f"n8n nodes[{index}].position",
        )
        raw_parameters = raw_node.get("parameters", {})
        if raw_parameters is None:
            raw_parameters = {}
        if not isinstance(raw_parameters, Mapping):
            raise EditorSerializationError(
                f"n8n nodes[{index}].parameters must be a mapping"
            )
        parameters = _sanitize_value(
            raw_parameters,
            f"nodes[{index}].config",
            stripped_fields,
        )
        node_dict: dict[str, Any] = {
            "id": node_id,
            "type": node_type,
            "label": original.get("label", name),
            "position": {"x": x, "y": y},
            "config": parameters,
        }
        for optional_key in ("size", "inputs", "outputs", "disabled", "notes"):
            if optional_key in original:
                node_dict[optional_key] = copy.deepcopy(original[optional_key])
        nodes.append(node_dict)

    raw_connections = payload.get("connections", {})
    if raw_connections is None:
        raw_connections = {}
    if not isinstance(raw_connections, Mapping):
        raise EditorSerializationError("n8n connections must be a mapping")
    node_lookup = {node["id"]: node for node in nodes}
    original_edge_lookup: dict[tuple[str, str, str, str], Mapping[str, Any]] = {}
    original_edge_order: dict[tuple[str, str, str, str], int] = {}
    for edge_index, edge in enumerate(original_edges):
        if not isinstance(edge, Mapping):
            continue
        key = (
            str(edge.get("source", "")),
            str(edge.get("target", "")),
            str(edge.get("source_port", DEFAULT_SOURCE_PORT)),
            str(edge.get("target_port", DEFAULT_TARGET_PORT)),
        )
        original_edge_lookup.setdefault(key, edge)
        original_edge_order.setdefault(key, edge_index)

    edges: list[dict[str, Any]] = []
    used_edge_ids: set[str] = set()
    edge_counter = 0
    for source_name, connection in raw_connections.items():
        if source_name not in name_to_id:
            raise EditorSerializationError(
                f"n8n connection references unknown source node {source_name!r}"
            )
        if not isinstance(connection, Mapping):
            raise EditorSerializationError(
                f"n8n connection for {source_name!r} must be a mapping"
            )
        source_id = name_to_id[source_name]
        source_node = node_lookup[source_id]
        main = connection.get("main", [])
        if isinstance(main, (str, bytes, bytearray, Mapping)) or not isinstance(main, Sequence):
            raise EditorSerializationError(
                f"n8n connections[{source_name!r}].main must be a list"
            )
        output_ports = source_node.get("outputs", [])
        for output_index, targets in enumerate(main):
            if isinstance(targets, (str, bytes, bytearray, Mapping)) or not isinstance(
                targets, Sequence
            ):
                raise EditorSerializationError(
                    f"n8n connections[{source_name!r}].main[{output_index}] must be a list"
                )
            if output_index < len(output_ports) and isinstance(output_ports[output_index], Mapping):
                source_port = output_ports[output_index].get("id", DEFAULT_SOURCE_PORT)
            elif output_index == 0:
                source_port = DEFAULT_SOURCE_PORT
            else:
                source_port = f"out-{output_index}"
            for target in targets:
                if not isinstance(target, Mapping):
                    raise EditorSerializationError(
                        f"n8n connection target from {source_name!r} must be a mapping"
                    )
                target_name = target.get("node")
                if not isinstance(target_name, str) or target_name not in name_to_id:
                    raise EditorSerializationError(
                        f"n8n connection references unknown target node {target_name!r}"
                    )
                target_id = name_to_id[target_name]
                target_node = node_lookup[target_id]
                target_index = target.get("index", 0)
                if isinstance(target_index, bool) or not isinstance(target_index, int) or target_index < 0:
                    raise EditorSerializationError(
                        f"n8n connection target index for {target_name!r} must be non-negative"
                    )
                target_ports = target_node.get("inputs", [])
                if target_index < len(target_ports) and isinstance(target_ports[target_index], Mapping):
                    target_port = target_ports[target_index].get("id", DEFAULT_TARGET_PORT)
                elif target_index == 0:
                    target_port = DEFAULT_TARGET_PORT
                else:
                    target_port = f"in-{target_index}"
                target_type = target.get("type", "main")
                if target_type != "main":
                    warnings.append(
                        f"connection {source_name!r} -> {target_name!r}: "
                        f"unsupported type {target_type!r}; imported as main"
                    )
                edge_key = (source_id, target_id, str(source_port), str(target_port))
                original_edge = original_edge_lookup.get(edge_key, {})
                requested_id = original_edge.get("id")
                if not isinstance(requested_id, str) or not requested_id:
                    edge_counter += 1
                    requested_id = f"edge-{edge_counter}"
                edge_id = _unique_id(requested_id, used_edge_ids)
                edge_dict: dict[str, Any] = {
                    "id": edge_id,
                    "source": source_id,
                    "target": target_id,
                    "source_port": source_port,
                    "target_port": target_port,
                }
                if "label" in original_edge:
                    edge_dict["label"] = copy.deepcopy(original_edge["label"])
                if "condition" in original_edge:
                    edge_dict["condition"] = copy.deepcopy(original_edge["condition"])
                edges.append(edge_dict)

    if original_edge_order:
        edges.sort(
            key=lambda item: original_edge_order.get(
                (
                    str(item["source"]),
                    str(item["target"]),
                    str(item["source_port"]),
                    str(item["target_port"]),
                ),
                len(original_edges),
            )
        )

    document_dict["nodes"] = nodes
    document_dict["edges"] = edges
    document_dict.setdefault("groups", [])
    node_dicts = {str(node["id"]): node for node in nodes}
    for edge in edges:
        source_node = node_dicts.get(str(edge["source"]))
        target_node = node_dicts.get(str(edge["target"]))
        if source_node is not None:
            _ensure_port(source_node, "outputs", str(edge["source_port"]))
        if target_node is not None:
            _ensure_port(target_node, "inputs", str(edge["target_port"]))
    document = document_from_dict(document_dict)
    return ImportResult(
        document=document,
        warnings=tuple(warnings),
        stripped_fields=tuple(stripped_fields),
    )


__all__ = [
    "GENERIC_FORMAT",
    "ImportResult",
    "N8N_FORMAT",
    "NATIVE_FORMAT",
    "export_generic",
    "export_n8n",
    "export_native",
    "import_generic",
    "import_n8n",
    "import_native",
]

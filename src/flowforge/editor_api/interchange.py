"""Editor document import/export adapters for native, generic, and n8n formats."""

from __future__ import annotations

import hashlib
import importlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ..editor import (
    EditorDocument,
    EditorEdge,
    EditorGroup,
    EditorNode,
    EditorPort,
    EditorSerializationError,
    Point,
    Size,
    Viewport,
    document_from_dict,
    document_to_dict,
)
from ..editor._core import thaw_json

FORMATS = ("native", "generic", "n8n")
NATIVE_FORMAT = "flowforge-editor"
SECRET_KEYS = frozenset(
    {
        "credentials",
        "credential",
        "apikey",
        "api_key",
        "password",
        "passwd",
        "secret",
        "client_secret",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "auth",
        "private_key",
        "privatekey",
    }
)
_SECRET_SUFFIXES = ("_secret", "_token", "_password", "_apikey", "_api_key")


@dataclass(frozen=True, slots=True)
class ImportResult:
    """Normalized result returned by all interchange importers."""

    document: EditorDocument
    warnings: tuple[str, ...] = ()
    stripped_fields: tuple[str, ...] = ()


def normalize_format(value: object, *, default: str = "native") -> str:
    """Normalize and validate a public format name."""

    if value is None or (isinstance(value, str) and not value.strip()):
        value = default
    if not isinstance(value, str):
        raise EditorSerializationError(
            "format must be a string",
            details={"field": "format", "value_type": type(value).__name__},
        )
    normalized = value.strip().lower().replace("_", "-")
    aliases = {
        "flowforge": "native",
        "flowforge-editor": "native",
        "flowforge-generic": "generic",
        "n8n-workflow": "n8n",
        "workflow": "generic",
    }
    normalized = aliases.get(normalized, normalized)
    if normalized not in FORMATS:
        raise EditorSerializationError(
            f"unsupported interchange format {value!r}",
            details={"field": "format", "value": value, "allowed": list(FORMATS)},
        )
    return normalized


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _checksum(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _is_secret_key(key: str) -> bool:
    lowered = key.strip().casefold()
    compact = lowered.replace("-", "_")
    return compact in SECRET_KEYS or any(
        compact.endswith(suffix) for suffix in _SECRET_SUFFIXES
    )


def strip_secrets(value: Any, *, path: str = "") -> tuple[Any, list[str]]:
    """Deep-copy a JSON value while replacing sensitive mapping keys."""

    stripped: list[str] = []
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, nested in value.items():
            key_text = str(key)
            child_path = f"{path}.{key_text}" if path else key_text
            if _is_secret_key(key_text):
                stripped.append(child_path)
                continue
            cleaned[key], child_stripped = strip_secrets(nested, path=child_path)
            stripped.extend(child_stripped)
        return cleaned, stripped
    if isinstance(value, (list, tuple)):
        items: list[Any] = []
        for index, nested in enumerate(value):
            child_path = f"{path}[{index}]"
            item, child_stripped = strip_secrets(nested, path=child_path)
            items.append(item)
            stripped.extend(child_stripped)
        return items, stripped
    return value, stripped


def _strip_document(document: EditorDocument) -> tuple[dict[str, Any], list[str]]:
    payload = document_to_dict(document)
    for index, node in enumerate(payload.get("nodes", [])):
        cleaned, stripped = strip_secrets(
            node.get("config", {}), path=f"nodes[{index}].config"
        )
        node["config"] = cleaned
        payload.setdefault("stripped_fields", [])
        payload["stripped_fields"].extend(stripped)
    stripped_fields = payload.pop("stripped_fields", [])
    return payload, stripped_fields


def _utc_now_text() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _format_matches(payload: Mapping[str, Any], names: tuple[str, ...]) -> bool:
    raw = payload.get("format")
    if not isinstance(raw, str):
        return False
    normalized = raw.strip().lower().replace("_", "-")
    return normalized in names


def _external_interchange() -> Any | None:
    try:
        return importlib.import_module("flowforge.editor.interchange")
    except ImportError:
        return None


def _normalize_external_import(result: Any) -> ImportResult:
    if isinstance(result, ImportResult):
        return result
    if isinstance(result, Mapping):
        return ImportResult(
            document=result["document"],
            warnings=tuple(result.get("warnings", ())),
            stripped_fields=tuple(result.get("stripped_fields", ())),
        )
    return ImportResult(
        document=result.document,
        warnings=tuple(getattr(result, "warnings", ())),
        stripped_fields=tuple(getattr(result, "stripped_fields", ())),
    )


def export_native(document: EditorDocument) -> tuple[dict[str, Any], list[str]]:
    """Export a native FlowForge editor envelope."""

    external = _external_interchange()
    if external is not None and hasattr(external, "export_native") and hasattr(external, "strip_secrets"):
        envelope = dict(external.export_native(document))
        stripped = list(getattr(external, "stripped_fields", ()))
        if not stripped and hasattr(external, "last_stripped_fields"):
            stripped = list(external.last_stripped_fields)
        return envelope, stripped
    exported, stripped = _strip_document(document)
    envelope = {
        "format": NATIVE_FORMAT,
        "schema_version": 1,
        "exported_at": _utc_now_text(),
        "checksum": _checksum(exported),
        "document": exported,
    }
    return envelope, stripped


def import_native(data: Mapping[str, Any] | EditorDocument) -> ImportResult:
    """Import a native envelope with checksum verification."""

    if isinstance(data, EditorDocument):
        return ImportResult(document=data)
    if not isinstance(data, Mapping):
        raise EditorSerializationError("native package must be an object", path="$")
    external = _external_interchange()
    if external is not None and hasattr(external, "import_native") and "format" in data:
        try:
            return _normalize_external_import(external.import_native(data))
        except Exception:
            pass
    raw_document = data.get("document", data)
    if not isinstance(raw_document, Mapping):
        raise EditorSerializationError("document must be an object", path="document")
    expected = data.get("checksum")
    if expected is not None:
        if not isinstance(expected, str):
            raise EditorSerializationError("checksum must be a string", path="checksum")
        actual = _checksum(raw_document)
        if actual != expected:
            raise EditorSerializationError(
                "native package checksum mismatch",
                path="checksum",
                details={"expected": expected, "actual": actual},
            )
    sanitized, stripped = strip_secrets(raw_document)
    document = document_from_dict(sanitized)
    warnings: list[str] = []
    if data.get("format") not in (None, NATIVE_FORMAT):
        warnings.append(f"unexpected native format marker {data.get('format')!r}")
    return ImportResult(document, tuple(warnings), tuple(stripped))


def export_generic(document: EditorDocument) -> tuple[dict[str, Any], list[str]]:
    """Export the portable generic graph representation."""

    exported, stripped = _strip_document(document)
    nodes = [
        {
            "id": node["id"],
            "type": node["type"],
            "label": node["label"],
            "x": node["position"]["x"],
            "y": node["position"]["y"],
            "data": node["config"],
        }
        for node in exported["nodes"]
    ]
    edges = [
        {
            "id": edge["id"],
            "source": edge["source"],
            "target": edge["target"],
            "source_port": edge["source_port"],
            "target_port": edge["target_port"],
        }
        for edge in exported["edges"]
    ]
    payload = {
        "format": "flowforge-generic",
        "id": document.id,
        "name": document.name,
        "nodes": nodes,
        "edges": edges,
    }
    if document.groups:
        payload["groups"] = exported["groups"]
    return payload, stripped


def _node_ports(value: Any) -> tuple[EditorPort, ...]:
    if not isinstance(value, list):
        return ()
    ports: list[EditorPort] = []
    for item in value:
        if isinstance(item, str) and item:
            ports.append(EditorPort(item))
        elif isinstance(item, Mapping) and isinstance(item.get("id"), str):
            ports.append(
                EditorPort(
                    item["id"],
                    label=str(item.get("label", "")),
                    type=str(item.get("type", "any")),
                    required=bool(item.get("required", False)),
                )
            )
    return tuple(ports)


def _ensure_ports(
    inputs: list[EditorPort],
    outputs: list[EditorPort],
    port_id: str,
    *,
    output: bool,
) -> None:
    target = outputs if output else inputs
    if port_id and all(port.id != port_id for port in target):
        target.append(EditorPort(port_id))


def _parse_generic_nodes_edges(
    raw_nodes: Any,
    raw_edges: Any,
    *,
    document_id: str,
    document_name: str,
    metadata: Mapping[str, Any] | None = None,
    groups: Any = None,
    viewport: Any = None,
) -> EditorDocument:
    if raw_nodes is None:
        raw_nodes = []
    if raw_edges is None:
        raw_edges = []
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        raise EditorSerializationError("nodes and edges must be arrays", path="$")
    input_ports: dict[str, list[EditorPort]] = defaultdict(list)
    output_ports: dict[str, list[EditorPort]] = defaultdict(list)
    for edge in raw_edges:
        if not isinstance(edge, Mapping):
            raise EditorSerializationError("edge must be an object", path="edges")
        source = edge.get("source")
        target = edge.get("target")
        source_port = edge.get("source_port", "out") or "out"
        target_port = edge.get("target_port", "in") or "in"
        if isinstance(source, str):
            _ensure_ports(input_ports[source], output_ports[source], str(source_port), output=True)
        if isinstance(target, str):
            _ensure_ports(input_ports[target], output_ports[target], str(target_port), output=False)

    nodes: list[EditorNode] = []
    for index, item in enumerate(raw_nodes):
        if not isinstance(item, Mapping):
            raise EditorSerializationError("node must be an object", path=f"nodes[{index}]")
        node_id = item.get("id")
        if not isinstance(node_id, str) or not node_id.strip():
            raise EditorSerializationError("missing node id", path=f"nodes[{index}].id")
        node_type = item.get("type", "action")
        if not isinstance(node_type, str) or not node_type.strip():
            raise EditorSerializationError("invalid node type", path=f"nodes[{index}].type")
        label = item.get("label", "")
        if not isinstance(label, str):
            raise EditorSerializationError("label must be a string", path=f"nodes[{index}].label")
        x = item.get("position", (item.get("x", 0), item.get("y", 0)))
        if isinstance(x, Mapping):
            px, py = x.get("x", 0), x.get("y", 0)
        elif isinstance(x, (list, tuple)) and len(x) == 2:
            px, py = x
        else:
            px, py = item.get("x", 0), item.get("y", 0)
        if isinstance(px, bool) or isinstance(py, bool) or not isinstance(px, (int, float)) or not isinstance(py, (int, float)):
            raise EditorSerializationError("coordinates must be numbers", path=f"nodes[{index}]")
        raw_inputs = item.get("inputs")
        raw_outputs = item.get("outputs")
        inputs = list(_node_ports(raw_inputs)) if raw_inputs is not None else list(input_ports[node_id])
        outputs = list(_node_ports(raw_outputs)) if raw_outputs is not None else list(output_ports[node_id])
        for edge in raw_edges:
            if not isinstance(edge, Mapping):
                continue
            if edge.get("source") == node_id:
                _ensure_ports(inputs, outputs, str(edge.get("source_port", "out") or "out"), output=True)
            if edge.get("target") == node_id:
                _ensure_ports(inputs, outputs, str(edge.get("target_port", "in") or "in"), output=False)
        data = item.get("data", item.get("config", item.get("parameters", {})))
        if data is None:
            data = {}
        if not isinstance(data, Mapping):
            raise EditorSerializationError("node data must be an object", path=f"nodes[{index}].data")
        nodes.append(
            EditorNode(
                id=node_id,
                type=node_type,
                label=label,
                position=Point(float(px), float(py)),
                size=Size(200.0, 80.0),
                config=data,
                inputs=tuple(inputs),
                outputs=tuple(outputs),
                notes=str(item.get("notes", "")) if item.get("notes") is not None else "",
            )
        )
    edges: list[EditorEdge] = []
    for index, item in enumerate(raw_edges):
        if not isinstance(item, Mapping):
            raise EditorSerializationError("edge must be an object", path=f"edges[{index}]")
        source = item.get("source")
        target = item.get("target")
        if not isinstance(source, str) or not source.strip() or not isinstance(target, str) or not target.strip():
            raise EditorSerializationError("edge endpoints must be non-empty strings", path=f"edges[{index}]")
        edge_id = item.get("id") or f"edge-{index + 1}"
        edges.append(
            EditorEdge(
                id=str(edge_id),
                source=source,
                target=target,
                source_port=str(item.get("source_port", "out") or "out"),
                target_port=str(item.get("target_port", "in") or "in"),
                label=str(item.get("label", "")),
                condition=item.get("condition") if isinstance(item.get("condition"), str) else None,
            )
        )
    group_models: list[EditorGroup] = []
    if groups:
        if not isinstance(groups, list):
            raise EditorSerializationError("groups must be an array", path="groups")
        for index, group in enumerate(groups):
            if not isinstance(group, Mapping):
                raise EditorSerializationError("group must be an object", path=f"groups[{index}]")
            group_models.append(
                EditorGroup(
                    id=str(group.get("id", f"group-{index + 1}")),
                    label=str(group.get("label", "")),
                    node_ids=tuple(group.get("node_ids", ())),
                    color=str(group.get("color", "#6366f1")),
                    collapsed=bool(group.get("collapsed", False)),
                )
            )
    return EditorDocument(
        id=document_id,
        name=document_name,
        nodes=tuple(nodes),
        edges=tuple(edges),
        groups=tuple(group_models),
        viewport=viewport if isinstance(viewport, Mapping) else None,
        metadata=dict(metadata or {}),
    )


def import_generic(
    data: Mapping[str, Any],
    *,
    document_id: str | None = None,
    document_name: str | None = None,
) -> ImportResult:
    """Import a generic graph payload into an EditorDocument."""

    if not isinstance(data, Mapping):
        raise EditorSerializationError("generic payload must be an object", path="$")
    resolved_id = document_id or data.get("id") or "imported"
    resolved_name = document_name if document_name is not None else data.get("name", "")
    if not isinstance(resolved_id, str) or not resolved_id.strip():
        raise EditorSerializationError("document id must be a non-empty string", path="id")
    if not isinstance(resolved_name, str):
        raise EditorSerializationError("document name must be a string", path="name")
    document = _parse_generic_nodes_edges(
        data.get("nodes", []),
        data.get("edges", []),
        document_id=resolved_id,
        document_name=resolved_name,
        metadata=data.get("metadata") if isinstance(data.get("metadata"), Mapping) else None,
        groups=data.get("groups"),
        viewport=data.get("viewport"),
    )
    return ImportResult(document=document)


def _unique_name(base: str, used: set[str]) -> str:
    candidate = base.strip() or "node"
    if candidate not in used:
        used.add(candidate)
        return candidate
    suffix = 2
    while f"{candidate}_{suffix}" in used:
        suffix += 1
    unique = f"{candidate}_{suffix}"
    used.add(unique)
    return unique


def export_n8n(document: EditorDocument) -> tuple[dict[str, Any], list[str]]:
    """Export a workflow-like n8n representation."""

    exported, stripped = _strip_document(document)
    used_names: set[str] = set()
    name_by_id: dict[str, str] = {}
    n8n_nodes: list[dict[str, Any]] = []
    for node in exported["nodes"]:
        base_name = node["label"].strip() or node["id"]
        name = _unique_name(base_name, used_names)
        name_by_id[node["id"]] = name
        n8n_nodes.append(
            {
                "id": node["id"],
                "name": name,
                "type": node["type"],
                "position": [node["position"]["x"], node["position"]["y"]],
                "parameters": node["config"],
                "_flowforge_ports": {
                    "inputs": node["inputs"],
                    "outputs": node["outputs"],
                },
            }
        )
    node_by_id = {node["id"]: node for node in exported["nodes"]}
    connections: dict[str, dict[str, list[list[dict[str, Any]]]]] = {}
    for edge in exported["edges"]:
        source_name = name_by_id.get(edge["source"], edge["source"])
        target_name = name_by_id.get(edge["target"], edge["target"])
        source_node = node_by_id.get(edge["source"], {})
        target_node = node_by_id.get(edge["target"], {})
        source_ports = [port["id"] for port in source_node.get("outputs", [])]
        target_ports = [port["id"] for port in target_node.get("inputs", [])]
        source_index = source_ports.index(edge["source_port"]) if edge["source_port"] in source_ports else 0
        target_index = target_ports.index(edge["target_port"]) if edge["target_port"] in target_ports else 0
        main = connections.setdefault(source_name, {}).setdefault("main", [])
        while len(main) <= source_index:
            main.append([])
        main[source_index].append(
            {
                "node": target_name,
                "type": "main",
                "index": target_index,
                "source_port": edge["source_port"],
                "target_port": edge["target_port"],
            }
        )
    payload: dict[str, Any] = {
        "format": "n8n",
        "id": document.id,
        "name": document.name,
        "nodes": n8n_nodes,
        "connections": connections,
    }
    if document.groups or document.metadata:
        payload["_flowforge"] = {
            "groups": exported["groups"],
            "viewport": exported["viewport"],
            "metadata": exported["metadata"],
        }
    return payload, stripped


def import_n8n(
    data: Mapping[str, Any],
    *,
    document_id: str | None = None,
    document_name: str | None = None,
) -> ImportResult:
    """Import an n8n-style workflow payload."""

    if not isinstance(data, Mapping):
        raise EditorSerializationError("n8n payload must be an object", path="$")
    raw_nodes = data.get("nodes", [])
    if not isinstance(raw_nodes, list):
        raise EditorSerializationError("nodes must be an array", path="nodes")
    warnings: list[str] = []
    generic_nodes: list[dict[str, Any]] = []
    name_to_id: dict[str, str] = {}
    used_ids: set[str] = set()
    for index, item in enumerate(raw_nodes):
        if not isinstance(item, Mapping):
            raise EditorSerializationError("node must be an object", path=f"nodes[{index}]")
        raw_name = item.get("name", item.get("id", f"node-{index + 1}"))
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise EditorSerializationError("node name must be a non-empty string", path=f"nodes[{index}].name")
        raw_id = item.get("id") if isinstance(item.get("id"), str) and item.get("id").strip() else raw_name
        node_id = raw_id
        suffix = 2
        while node_id in used_ids:
            node_id = f"{raw_id}_{suffix}"
            suffix += 1
        used_ids.add(node_id)
        name_to_id[raw_name] = node_id
        raw_type = item.get("type", "action")
        if not isinstance(raw_type, str) or not raw_type.strip():
            raw_type = "action"
            warnings.append(f"node {raw_name!r} had an invalid type and was kept as generic")
        position = item.get("position", [0, 0])
        if isinstance(position, Mapping):
            x, y = position.get("x", 0), position.get("y", 0)
        elif isinstance(position, (list, tuple)) and len(position) == 2:
            x, y = position
        else:
            raise EditorSerializationError("position must be [x, y]", path=f"nodes[{index}].position")
        parameters = item.get("parameters", {})
        if not isinstance(parameters, Mapping):
            raise EditorSerializationError("parameters must be an object", path=f"nodes[{index}].parameters")
        ports = item.get("_flowforge_ports", {})
        if not isinstance(ports, Mapping):
            ports = {}
        generic_nodes.append(
            {
                "id": node_id,
                "type": raw_type,
                "label": raw_name if raw_name != node_id else str(item.get("name", raw_name)),
                "x": x,
                "y": y,
                "data": parameters,
                "inputs": ports.get("inputs", []),
                "outputs": ports.get("outputs", []),
            }
        )
    connections = data.get("connections", {})
    if connections is None:
        connections = {}
    if not isinstance(connections, Mapping):
        raise EditorSerializationError("connections must be an object", path="connections")
    generic_edges: list[dict[str, Any]] = []
    edge_count = 0
    for source_name, groups in connections.items():
        source_id = name_to_id.get(str(source_name), str(source_name))
        if source_id not in used_ids:
            warnings.append(f"connection source {source_name!r} was not found")
            continue
        if not isinstance(groups, Mapping):
            continue
        main = groups.get("main", [])
        if not isinstance(main, list):
            continue
        for output_index, targets in enumerate(main):
            if not isinstance(targets, list):
                continue
            for target in targets:
                if not isinstance(target, Mapping):
                    continue
                target_name = target.get("node")
                target_id = name_to_id.get(str(target_name), str(target_name))
                if target_id not in used_ids:
                    warnings.append(f"connection target {target_name!r} was not found")
                    continue
                edge_count += 1
                generic_edges.append(
                    {
                        "id": f"edge-{edge_count}",
                        "source": source_id,
                        "target": target_id,
                        "source_port": target.get("source_port") or "out",
                        "target_port": target.get("target_port") or "in",
                    }
                )
    flowforge = data.get("_flowforge", {})
    if not isinstance(flowforge, Mapping):
        flowforge = {}
    resolved_id = document_id or data.get("id") or "imported"
    resolved_name = document_name if document_name is not None else data.get("name", "")
    if not isinstance(resolved_id, str) or not resolved_id.strip():
        raise EditorSerializationError("document id must be a non-empty string", path="id")
    if not isinstance(resolved_name, str):
        raise EditorSerializationError("document name must be a string", path="name")
    document = _parse_generic_nodes_edges(
        generic_nodes,
        generic_edges,
        document_id=resolved_id,
        document_name=resolved_name,
        metadata=flowforge.get("metadata") if isinstance(flowforge.get("metadata"), Mapping) else None,
        groups=flowforge.get("groups"),
        viewport=flowforge.get("viewport"),
    )
    return ImportResult(document=document, warnings=tuple(warnings))


def export_document(document: EditorDocument, format: str = "native") -> tuple[dict[str, Any], list[str]]:
    """Dispatch export for a normalized format name."""

    normalized = normalize_format(format)
    if normalized == "native":
        return export_native(document)
    if normalized == "generic":
        return export_generic(document)
    return export_n8n(document)


def import_document(data: Mapping[str, Any], format: str | None = None) -> ImportResult:
    """Dispatch import, inferring the format from the payload format field."""

    if not isinstance(data, Mapping):
        raise EditorSerializationError("import payload must be an object", path="$")
    if format is None:
        marker = data.get("format")
        if _format_matches(data, ("flowforge-editor", "native", "flowforge")):
            normalized = "native"
        elif isinstance(data.get("connections"), Mapping):
            normalized = "n8n"
        elif isinstance(marker, str) and marker.strip().lower().replace("_", "-") in ("n8n", "n8n-workflow"):
            normalized = "n8n"
        else:
            normalized = "generic"
    else:
        normalized = normalize_format(format)
    if normalized == "native":
        return import_native(data)
    if normalized == "generic":
        return import_generic(data)
    return import_n8n(data)


__all__ = [
    "FORMATS",
    "ImportResult",
    "NATIVE_FORMAT",
    "export_document",
    "export_generic",
    "export_n8n",
    "export_native",
    "import_document",
    "import_generic",
    "import_n8n",
    "import_native",
    "normalize_format",
    "strip_secrets",
]

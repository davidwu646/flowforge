"""Machine-readable metadata describing built-in nodes."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from ..domain.enums import NodeType


@dataclass(frozen=True, slots=True)
class NodeSpec:
    """Metadata for one built-in ``(node_type, kind)`` pair."""

    key: str
    node_type: NodeType
    kind: str
    description: str
    config_schema: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible catalog entry."""

        return {
            "key": self.key,
            "node_type": self.node_type.value,
            "kind": self.kind,
            "description": self.description,
            "config_schema": copy.deepcopy(dict(self.config_schema)),
        }


def _spec(
    node_type: NodeType,
    kind: str,
    description: str,
    config_schema: Mapping[str, Any],
) -> NodeSpec:
    return NodeSpec(
        key=f"{node_type.value}.{kind}",
        node_type=node_type,
        kind=kind,
        description=description,
        config_schema=MappingProxyType(copy.deepcopy(dict(config_schema))),
    )


def _object_schema(
    properties: Mapping[str, Any],
    *,
    required: tuple[str, ...] = (),
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": copy.deepcopy(dict(properties)),
        "additionalProperties": True,
    }
    if required:
        schema["required"] = list(required)
    return schema


_NODE_SPECS: tuple[NodeSpec, ...] = (
    _spec(
        NodeType.TRIGGER,
        "manual",
        "Pass workflow run inputs through unchanged as a deep copy.",
        _object_schema({}),
    ),
    _spec(
        NodeType.ACTION,
        "set_fields",
        "Map output fields from constants, source paths, or safe templates.",
        _object_schema(
            {
                "fields": {"type": "object", "description": "target -> spec mapping"},
                "mode": {"enum": ["replace", "merge"], "default": "replace"},
                "source": {"description": "optional input source or template"},
                "unresolved": {"enum": ["error", "null", "keep"], "default": "error"},
            },
            required=("fields",),
        ),
    ),
    _spec(
        NodeType.ACTION,
        "transform",
        "Alias of set_fields for field mapping and template projection.",
        _object_schema(
            {
                "mapping": {"type": "object", "description": "target -> spec mapping"},
                "fields": {"type": "object"},
                "mode": {"enum": ["replace", "merge"], "default": "replace"},
            },
            required=("fields",),
        ),
    ),
    _spec(
        NodeType.ACTION,
        "json_transform",
        "Extract safe JSON paths, filter fields/rows, and rename keys without eval.",
        _object_schema(
            {
                "source": {"description": "input object, list, or template"},
                "extract": {"oneOf": ["string", "array"]},
                "filter": {"description": "include/exclude fields or row conditions"},
                "rename": {"type": "object"},
                "output": {"type": "object", "description": "target -> path"},
            }
        ),
    ),
    _spec(
        NodeType.ACTION,
        "csv_parse",
        "Parse CSV text with headers, optional type inference, and row error handling.",
        _object_schema(
            {
                "text": {"type": "string", "description": "CSV text or template"},
                "delimiter": {"type": "string", "default": ","},
                "has_header": {"type": "boolean", "default": True},
                "headers": {"type": "array", "items": {"type": "string"}},
                "infer_types": {"type": "boolean", "default": False},
                "on_error": {"enum": ["raise", "skip"], "default": "raise"},
            },
            required=("text",),
        ),
    ),
    _spec(
        NodeType.ACTION,
        "csv_format",
        "Serialize row objects or arrays to CSV text.",
        _object_schema(
            {
                "rows": {"type": "array"},
                "delimiter": {"type": "string", "default": ","},
                "headers": {"type": "array", "items": {"type": "string"}},
                "include_header": {"type": "boolean", "default": True},
            },
            required=("rows",),
        ),
    ),
    _spec(
        NodeType.CONDITION,
        "if",
        "Evaluate whitelisted comparisons and branch by completing or skipping.",
        _object_schema(
            {
                "source": {"description": "comparison source value"},
                "field": {"type": "string"},
                "operator": {
                    "type": "string",
                    "enum": [
                        "eq",
                        "ne",
                        "gt",
                        "gte",
                        "lt",
                        "lte",
                        "contains",
                        "not_contains",
                        "starts_with",
                        "ends_with",
                        "in",
                        "not_in",
                        "exists",
                        "is_null",
                        "truthy",
                        "falsy",
                        "matches",
                    ],
                },
                "value": {"description": "expected value"},
                "combine": {"enum": ["all", "any"], "default": "all"},
                "skip_on_false": {"type": "boolean", "default": True},
            }
        ),
    ),
    _spec(
        NodeType.LOOP,
        "for_each",
        "Apply bounded field extraction/mapping to every list item.",
        _object_schema(
            {
                "items": {"type": "array", "description": "list or template"},
                "fields": {"type": "object", "description": "item transform mapping"},
                "mapping": {"type": "object"},
                "extract": {"oneOf": ["string", "array"]},
                "max_items": {"type": "integer", "default": 1000, "maximum": 10000},
            },
            required=("items",),
        ),
    ),
    _spec(
        NodeType.DELAY,
        "wait",
        "Wait for a bounded number of seconds using an injectable sleep callable.",
        _object_schema(
            {
                "seconds": {"type": "number", "minimum": 0, "maximum": 300},
            },
            required=("seconds",),
        ),
    ),
    _spec(
        NodeType.ACTION,
        "http_request",
        "Send an HTTP(S) request with SSRF protection and structured responses.",
        _object_schema(
            {
                "method": {
                    "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
                    "default": "GET",
                },
                "url": {"type": "string", "format": "uri"},
                "headers": {"type": "object"},
                "body": {"description": "text or JSON-compatible body"},
                "json_body": {"description": "JSON body shorthand"},
                "timeout": {"type": "number", "default": 10, "maximum": 300},
                "response": {"enum": ["auto", "json", "text"], "default": "auto"},
                "raise_for_status": {"type": "boolean", "default": True},
                "allow_private": {"type": "boolean", "default": False},
                "max_response_bytes": {"type": "integer", "default": 1000000},
            },
            required=("url",),
        ),
    ),
)


def node_catalog() -> tuple[NodeSpec, ...]:
    """Return immutable built-in node metadata in deterministic order."""

    return _NODE_SPECS


def find_node_spec(node_type: NodeType | str, kind: str) -> NodeSpec | None:
    """Look up one catalog entry by node type and kind."""

    try:
        normalized = NodeType(node_type)
    except ValueError:
        return None
    for spec in _NODE_SPECS:
        if spec.node_type is normalized and spec.kind == kind:
            return spec
    return None

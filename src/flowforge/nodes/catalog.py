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
        "filter_rows",
        "Filter up to 100000 rows using whitelisted comparisons and all/any matching.",
        _object_schema(
            {
                "source": {
                    "type": "array",
                    "description": "row list, template, or safe reference",
                },
                "conditions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "field": {"type": "string"},
                            "operator": {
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
                                ]
                            },
                            "value": {"description": "expected comparison value"},
                        },
                        "required": ["field", "operator"],
                    },
                },
                "match": {"enum": ["all", "any"], "default": "all"},
            },
            required=("source", "conditions"),
        ),
    ),
    _spec(
        NodeType.ACTION,
        "sort_rows",
        "Stable multi-key sort with descending keys and explicit null placement.",
        _object_schema(
            {
                "source": {
                    "type": "array",
                    "description": "row list, template, or safe reference",
                },
                "keys": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "field": {"type": "string"},
                            "descending": {"type": "boolean", "default": False},
                        },
                        "required": ["field"],
                    },
                },
                "nulls": {"enum": ["first", "last"], "default": "last"},
            },
            required=("source", "keys"),
        ),
    ),
    _spec(
        NodeType.ACTION,
        "group_aggregate",
        "Group rows in first-seen order and compute count/sum/avg/min/max aggregates.",
        _object_schema(
            {
                "source": {
                    "type": "array",
                    "description": "row list, template, or safe reference",
                },
                "group_by": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                    ]
                },
                "aggregates": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "object",
                        "properties": {
                            "op": {"enum": ["count", "sum", "avg", "min", "max"]},
                            "field": {"type": "string"},
                        },
                        "required": ["op"],
                    },
                },
            },
            required=("source", "group_by", "aggregates"),
        ),
    ),
    _spec(
        NodeType.ACTION,
        "dedupe_rows",
        "Deduplicate rows by fields or whole-row canonical JSON, keeping first or last.",
        _object_schema(
            {
                "source": {
                    "type": "array",
                    "description": "row list, template, or safe reference",
                },
                "keys": {"type": "array", "items": {"type": "string"}},
                "keep": {"enum": ["first", "last"], "default": "first"},
            },
            required=("source",),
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
    _spec(
        NodeType.ACTION,
        "webhook_notify",
        "POST a JSON webhook with SSRF checks, optional HMAC signing, and injectable transport.",
        _object_schema(
            {
                "url": {"type": "string", "format": "uri"},
                "payload": {"description": "JSON-compatible payload with template support"},
                "json_body": {"description": "alias for payload"},
                "headers": {"type": "object"},
                "timeout": {"type": "number", "default": 10, "maximum": 300},
                "raise_for_status": {"type": "boolean", "default": True},
                "hmac_secret": {"type": "string", "writeOnly": True},
                "hmac_header": {"type": "string", "default": "X-Webhook-Signature"},
                "allow_private": {"type": "boolean", "default": False},
            },
            required=("url",),
        ),
    ),
    _spec(
        NodeType.ACTION,
        "slack_notify",
        "Send a Slack-compatible message with text and a validated blocks subset.",
        _object_schema(
            {
                "url": {"type": "string", "format": "uri"},
                "text": {"type": "string", "description": "message text or template"},
                "blocks": {
                    "type": "array",
                    "items": {"type": "object"},
                    "maxItems": 50,
                    "description": "Slack blocks subset: header, section, context, divider",
                },
                "headers": {"type": "object"},
                "timeout": {"type": "number", "default": 10, "maximum": 300},
                "raise_for_status": {"type": "boolean", "default": True},
                "hmac_secret": {"type": "string", "writeOnly": True},
                "hmac_header": {"type": "string", "default": "X-Webhook-Signature"},
                "allow_private": {"type": "boolean", "default": False},
            },
            required=("url",),
        ),
    ),
    _spec(
        NodeType.ACTION,
        "chat_webhook",
        "Send Slack, Feishu/Lark, or DingTalk-compatible chat webhook payloads.",
        _object_schema(
            {
                "provider": {
                    "enum": ["generic", "slack", "feishu", "lark", "dingtalk"],
                    "default": "generic",
                },
                "url": {"type": "string", "format": "uri"},
                "text": {"type": "string", "description": "message text, message, or template"},
                "blocks": {"type": "array", "items": {"type": "object"}},
                "msg_type": {"enum": ["text"], "default": "text"},
                "secret": {
                    "type": "string",
                    "writeOnly": True,
                    "description": "DingTalk signing secret or optional HMAC secret",
                },
                "hmac_secret": {"type": "string", "writeOnly": True},
                "hmac_header": {"type": "string", "default": "X-Webhook-Signature"},
                "headers": {"type": "object"},
                "timeout": {"type": "number", "default": 10, "maximum": 300},
                "raise_for_status": {"type": "boolean", "default": True},
                "allow_private": {"type": "boolean", "default": False},
            },
            required=("url",),
        ),
    ),
    _spec(
        NodeType.ACTION,
        "file_read",
        "Read a file inside the host-configured file_root with bounded size.",
        _object_schema(
            {
                "path": {
                    "type": "string",
                    "description": "relative path inside file_root or template",
                },
                "encoding": {
                    "enum": ["utf-8", "base64"],
                    "default": "utf-8",
                },
                "max_bytes": {
                    "type": "integer",
                    "default": 1048576,
                    "minimum": 1,
                    "maximum": 10485760,
                },
            },
            required=("path",),
        ),
    ),
    _spec(
        NodeType.ACTION,
        "file_write",
        "Atomically write a file inside the host-configured file_root.",
        _object_schema(
            {
                "path": {
                    "type": "string",
                    "description": "relative path inside file_root or template",
                },
                "content": {"type": "string", "description": "text or template"},
                "encoding": {
                    "enum": ["utf-8", "base64"],
                    "default": "utf-8",
                },
                "overwrite": {"type": "boolean", "default": False},
                "create_parents": {"type": "boolean", "default": False},
            },
            required=("path", "content"),
        ),
    ),
    _spec(
        NodeType.ACTION,
        "file_list",
        "List bounded entries under file_root without following symlinks.",
        _object_schema(
            {
                "path": {
                    "type": "string",
                    "default": ".",
                    "description": "relative directory inside file_root",
                },
                "pattern": {"type": "string", "default": "*"},
                "recursive": {"type": "boolean", "default": False},
                "max_entries": {
                    "type": "integer",
                    "default": 1000,
                    "minimum": 1,
                    "maximum": 10000,
                },
            }
        ),
    ),
    _spec(
        NodeType.ACTION,
        "send_email",
        "Send a text and/or HTML email through a host-injected email transport.",
        _object_schema(
            {
                "from": {"type": "string", "format": "email"},
                "to": {
                    "oneOf": [
                        {"type": "string", "format": "email"},
                        {"type": "array", "items": {"type": "string", "format": "email"}},
                    ]
                },
                "cc": {
                    "oneOf": [
                        {"type": "string", "format": "email"},
                        {"type": "array", "items": {"type": "string", "format": "email"}},
                    ]
                },
                "subject": {
                    "type": "string",
                    "maxLength": 998,
                    "description": "single-line subject or template",
                },
                "text": {
                    "type": "string",
                    "description": "plain-text body or template (up to 1 MiB with html)",
                },
                "html": {
                    "type": "string",
                    "description": "HTML body or template (up to 1 MiB with text)",
                },
                "reply_to": {"type": "string", "format": "email"},
            },
            required=("from", "to", "subject"),
        ),
    ),
    _spec(
        NodeType.ACTION,
        "sub_workflow",
        "Execute another registered workflow synchronously with cycle and depth guards.",
        _object_schema(
            {
                "workflow_id": {
                    "type": "string",
                    "description": "target workflow ID or safe template",
                },
                "input": {
                    "type": "object",
                    "description": "target field -> constant/path/template mapping",
                },
                "output_field": {
                    "type": "string",
                    "description": "optional field wrapping the child final output",
                },
            },
            required=("workflow_id",),
        ),
    ),
    _spec(
        NodeType.CONDITION,
        "switch",
        "Route to the first matching case branch; downstream if nodes gate each path.",
        _object_schema(
            {
                "cases": {
                    "type": "array",
                    "description": "ordered [{name, conditions, match?}] cases (max 50)",
                    "items": {"type": "object"},
                },
                "match": {"enum": ["all", "any"], "default": "all"},
                "default": {"type": "string", "description": "fallback branch name"},
                "source": {"description": "optional input source or template"},
                "skip_on_no_match": {"type": "boolean", "default": False},
            },
            required=("cases",),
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

"""Built-in FlowForge node library with config-kind dispatch."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..domain.enums import NodeType
from ..engine.handlers import HandlerRegistry
from . import condition, csv_nodes, json_nodes, loop, primitives
from . import http_request as http_request_module
from .catalog import NodeSpec, find_node_spec, node_catalog
from .condition import compare_values, if_condition
from .csv_nodes import csv_format, csv_parse
from .delay import DelayWaitNode, wait
from .errors import (
    HttpClientError,
    HttpNetworkError,
    HttpStatusError,
    NodeConfigError,
    NodeError,
    NodeExecutionError,
    UnsafeUrlError,
)
from .http_request import (
    HttpRequestNode,
    HttpResponse,
    Transport,
    http_request,
    validate_http_url,
)
from .json_nodes import json_transform
from .loop import for_each
from .paths import extract_reference, get_path, validate_path
from .primitives import manual_trigger, set_fields, transform


def register_builtin_nodes(
    registry: HandlerRegistry,
    *,
    sleep_fn: Callable[[float], Any] | None = None,
    opener: Any = None,
    transport: Transport | None = None,
    allow_private: bool = False,
    delay_max_seconds: float = 300.0,
) -> HandlerRegistry:
    """Register every built-in node kind and return the same registry.

    The injectable ``sleep_fn``, ``opener``, and ``transport`` arguments keep
    side effects out of tests. Calling with only ``registry`` uses production
    defaults and is fully backward compatible with type-level registration.
    """

    if not isinstance(registry, HandlerRegistry):
        raise NodeConfigError(
            "register_builtin_nodes expects a HandlerRegistry",
            details={"value_type": type(registry).__name__},
        )
    primitives.register_handlers(registry)
    json_nodes.register_handlers(registry)
    csv_nodes.register_handlers(registry)
    condition.register_handlers(registry)
    loop.register_handlers(registry)
    registry.register_kind(
        "delay",
        "wait",
        DelayWaitNode(sleep_fn, max_seconds=delay_max_seconds),
        default=True,
    )
    http_request_module.register_handlers(
        registry,
        opener=opener,
        transport=transport,
        allow_private=allow_private,
    )
    return registry


__all__ = [
    "DelayWaitNode",
    "HttpClientError",
    "HttpNetworkError",
    "HttpRequestNode",
    "HttpResponse",
    "HttpStatusError",
    "NodeConfigError",
    "NodeError",
    "NodeExecutionError",
    "NodeSpec",
    "NodeType",
    "Transport",
    "UnsafeUrlError",
    "compare_values",
    "csv_format",
    "csv_parse",
    "extract_reference",
    "find_node_spec",
    "for_each",
    "get_path",
    "http_request",
    "if_condition",
    "json_transform",
    "manual_trigger",
    "node_catalog",
    "register_builtin_nodes",
    "set_fields",
    "transform",
    "validate_http_url",
    "validate_path",
    "wait",
]

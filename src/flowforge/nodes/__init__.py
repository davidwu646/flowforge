"""Built-in FlowForge node library with config-kind dispatch."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from ..domain.enums import NodeType
from ..engine.handlers import HandlerRegistry
from . import (
    collections,
    condition,
    csv_nodes,
    email_nodes,
    file_nodes,
    json_nodes,
    loop,
    notify,
    primitives,
    subworkflow,
    switch as switch_module,
)
from . import http_request as http_request_module
from .catalog import NodeSpec, find_node_spec, node_catalog
from .collections import (
    MAX_COLLECTION_ROWS,
    dedupe_rows,
    filter_rows,
    group_aggregate,
    sort_rows,
)
from .condition import compare_values, if_condition
from .csv_nodes import csv_format, csv_parse
from .delay import DelayWaitNode, wait
from .email_nodes import (
    EmailMessage,
    EmailTransport,
    SendEmailNode,
    SmtpTransport,
    send_email,
)
from .errors import (
    HttpClientError,
    HttpNetworkError,
    HttpStatusError,
    NodeConfigError,
    NodeError,
    NodeExecutionError,
    UnsafeUrlError,
)
from .file_nodes import (
    FileListNode,
    FileReadNode,
    FileWriteNode,
    file_list,
    file_read,
    file_write,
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
from .notify import (
    SIGNATURE_HEADER,
    ChatWebhookNode,
    SlackNotifyNode,
    WebhookNotifyNode,
    chat_webhook,
    slack_notify,
    webhook_notify,
)
from .paths import extract_reference, get_path, validate_path
from .primitives import manual_trigger, set_fields, transform
from .switch import MAX_SWITCH_CASES, switch
from .subworkflow import (
    DEFAULT_MAX_SUBWORKFLOW_DEPTH,
    MAX_SUBWORKFLOW_DEPTH,
    InMemoryWorkflowResolver,
    SubWorkflowNode,
    SubWorkflowResolver,
    sub_workflow,
)


def register_builtin_nodes(
    registry: HandlerRegistry,
    *,
    sleep_fn: Callable[[float], Any] | None = None,
    opener: Any = None,
    transport: Transport | None = None,
    allow_private: bool = False,
    delay_max_seconds: float = 300.0,
    file_root: str | os.PathLike[str] | None = None,
    email_transport: EmailTransport | None = None,
    subworkflow_resolver: SubWorkflowResolver | None = None,
    max_subworkflow_depth: int = DEFAULT_MAX_SUBWORKFLOW_DEPTH,
) -> HandlerRegistry:
    """Register every built-in node kind and return the same registry.

    The injectable ``sleep_fn``, ``opener``, and ``transport`` arguments keep
    side effects out of tests. File nodes require an explicit ``file_root``,
    email nodes require an explicit ``email_transport``, and sub-workflow nodes
    require an explicit ``subworkflow_resolver``; without them they remain
    registered but raise ``NodeConfigError`` on execution. Calling with only
    ``registry`` is fully backward compatible with type-level registration.
    """

    if not isinstance(registry, HandlerRegistry):
        raise NodeConfigError(
            "register_builtin_nodes expects a HandlerRegistry",
            details={"value_type": type(registry).__name__},
        )
    primitives.register_handlers(registry)
    json_nodes.register_handlers(registry)
    collections.register_handlers(registry)
    csv_nodes.register_handlers(registry)
    condition.register_handlers(registry)
    switch_module.register_handlers(registry)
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
    notify.register_handlers(
        registry,
        transport=transport,
        allow_private=allow_private,
    )
    file_nodes.register_handlers(registry, file_root=file_root)
    email_nodes.register_handlers(registry, email_transport=email_transport)
    subworkflow.register_handlers(
        registry,
        resolver=subworkflow_resolver,
        max_subworkflow_depth=max_subworkflow_depth,
    )
    return registry


__all__ = [
    "DEFAULT_MAX_SUBWORKFLOW_DEPTH",
    "DelayWaitNode",
    "EmailMessage",
    "EmailTransport",
    "FileListNode",
    "FileReadNode",
    "FileWriteNode",
    "HttpClientError",
    "HttpNetworkError",
    "HttpRequestNode",
    "HttpResponse",
    "HttpStatusError",
    "InMemoryWorkflowResolver",
    "MAX_COLLECTION_ROWS",
    "MAX_SWITCH_CASES",
    "MAX_SUBWORKFLOW_DEPTH",
    "NodeConfigError",
    "NodeError",
    "NodeExecutionError",
    "NodeSpec",
    "NodeType",
    "SIGNATURE_HEADER",
    "SendEmailNode",
    "SlackNotifyNode",
    "SmtpTransport",
    "SubWorkflowNode",
    "SubWorkflowResolver",
    "Transport",
    "UnsafeUrlError",
    "WebhookNotifyNode",
    "ChatWebhookNode",
    "chat_webhook",
    "compare_values",
    "csv_format",
    "csv_parse",
    "dedupe_rows",
    "extract_reference",
    "filter_rows",
    "find_node_spec",
    "file_list",
    "file_read",
    "file_write",
    "for_each",
    "get_path",
    "group_aggregate",
    "http_request",
    "if_condition",
    "json_transform",
    "manual_trigger",
    "node_catalog",
    "register_builtin_nodes",
    "send_email",
    "slack_notify",
    "set_fields",
    "sort_rows",
    "sub_workflow",
    "switch",
    "transform",
    "validate_http_url",
    "validate_path",
    "wait",
    "webhook_notify",
]

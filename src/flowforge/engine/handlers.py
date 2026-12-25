"""Node handler protocol and backward-compatible type/kind handler registry."""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from ..domain.enums import NodeType
from ..domain.errors import InvalidNodeTypeError, ValidationError
from ..domain.models import NodeDefinition
from .context import ExecutionContext
from .errors import (
    DuplicateHandlerError,
    UnknownNodeHandlerError,
    UnknownNodeKindError,
)
from .models import NodeResult

_KIND_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


@runtime_checkable
class NodeHandler(Protocol):
    """Synchronous callable that executes one node in its execution context."""

    def __call__(self, context: ExecutionContext) -> NodeResult | object:
        """Execute the node and return a NodeResult or any plain output value."""


def _coerce_node_type(
    value: NodeType | str,
    *,
    node_id: str | None = None,
) -> NodeType:
    if isinstance(value, NodeType):
        return value
    if isinstance(value, str):
        try:
            return NodeType(value)
        except ValueError as exc:
            raise InvalidNodeTypeError(value, node_id=node_id) from exc
    raise InvalidNodeTypeError(value, node_id=node_id)


class HandlerRegistry:
    """Map node types to legacy handlers and optional config-kind handlers.

    ``register`` retains its original type-level behavior. ``register_kind``
    adds config-kind dispatch for a node type. When kind handlers exist for a
    type, ``get`` returns a dispatcher that reads ``context.node.config['kind']``
    (falling back to a registered default kind, then a legacy type handler).
    """

    def __init__(
        self,
        handlers: Mapping[NodeType | str, NodeHandler] | None = None,
    ) -> None:
        self._handlers: dict[NodeType, NodeHandler] = {}
        self._kind_handlers: dict[NodeType, dict[str, NodeHandler]] = {}
        self._default_kinds: dict[NodeType, str] = {}
        self._dispatchers: dict[NodeType, NodeHandler] = {}
        if handlers is not None:
            if not isinstance(handlers, Mapping):
                raise ValidationError(
                    "HandlerRegistry initial handlers must be a mapping",
                    details={
                        "field": "handlers",
                        "value_type": type(handlers).__name__,
                    },
                )
            for node_type, handler in handlers.items():
                self.register(node_type, handler)

    def register(self, node_type: NodeType | str, handler: NodeHandler) -> None:
        """Register a handler, rejecting duplicate or invalid registrations."""

        normalized = _coerce_node_type(node_type)
        if not callable(handler):
            raise ValidationError(
                f"Handler for node type {normalized.value!r} must be callable",
                details={
                    "node_type": normalized.value,
                    "value_type": type(handler).__name__,
                },
            )
        if normalized in self._handlers:
            raise DuplicateHandlerError(normalized)
        self._handlers[normalized] = handler

    def register_kind(
        self,
        node_type: NodeType | str,
        kind: str,
        handler: NodeHandler,
        *,
        default: bool = False,
    ) -> None:
        """Register a handler for one config ``kind`` under a node type."""

        normalized = _coerce_node_type(node_type)
        if not isinstance(kind, str) or _KIND_PATTERN.fullmatch(kind) is None:
            raise ValidationError(
                f"Node kind for {normalized.value!r} must match {_KIND_PATTERN.pattern}",
                details={
                    "node_type": normalized.value,
                    "kind": repr(kind),
                    "pattern": _KIND_PATTERN.pattern,
                },
            )
        if not isinstance(default, bool):
            raise ValidationError(
                "HandlerRegistry.register_kind default must be a boolean",
                details={"field": "default", "value_type": type(default).__name__},
            )
        if not callable(handler):
            raise ValidationError(
                f"Handler for {normalized.value!r}.{kind} must be callable",
                details={
                    "node_type": normalized.value,
                    "kind": kind,
                    "value_type": type(handler).__name__,
                },
            )
        kinds = self._kind_handlers.setdefault(normalized, {})
        if kind in kinds:
            raise DuplicateHandlerError(normalized, kind=kind)
        if default and normalized in self._default_kinds:
            raise ValidationError(
                f"A default kind is already registered for {normalized.value!r}",
                details={
                    "node_type": normalized.value,
                    "default_kind": self._default_kinds[normalized],
                    "kind": kind,
                },
            )
        kinds[kind] = handler
        if default:
            self._default_kinds[normalized] = kind
        self._dispatchers.pop(normalized, None)

    def _resolve_kind_handler(
        self,
        node_type: NodeType,
        kind: object,
        *,
        node_id: str | None = None,
    ) -> NodeHandler:
        normalized_kind = kind.strip() if isinstance(kind, str) else None
        kinds = self._kind_handlers.get(node_type, {})
        if normalized_kind and normalized_kind in kinds:
            return kinds[normalized_kind]
        fallback = self._handlers.get(node_type)
        if fallback is not None and normalized_kind:
            return fallback
        raise UnknownNodeKindError(
            node_type,
            kind,
            node_id=node_id,
            allowed=tuple(sorted(kinds)),
        )

    def _dispatcher_for(self, node_type: NodeType) -> NodeHandler:
        cached = self._dispatchers.get(node_type)
        if cached is not None:
            return cached

        def dispatch(context: ExecutionContext) -> NodeResult | object:
            node = context.node
            if node is None:
                raise UnknownNodeKindError(
                    node_type,
                    None,
                    allowed=tuple(sorted(self._kind_handlers.get(node_type, {}))),
                )
            raw_kind = node.config.get("kind")
            if raw_kind is None:
                raw_kind = self._default_kinds.get(node_type)
            if raw_kind is None:
                fallback = self._handlers.get(node_type)
                if fallback is not None:
                    return fallback(context)
                raise UnknownNodeKindError(
                    node_type,
                    None,
                    node_id=node.id,
                    allowed=tuple(sorted(self._kind_handlers.get(node_type, {}))),
                )
            handler = self._resolve_kind_handler(
                node_type,
                raw_kind,
                node_id=node.id,
            )
            return handler(context)

        self._dispatchers[node_type] = dispatch
        return dispatch

    def get(
        self,
        node_type: NodeType | str,
        *,
        node_id: str | None = None,
        kind: str | None = None,
    ) -> NodeHandler:
        """Return a type/kind handler, preserving the legacy lookup behavior."""

        normalized = _coerce_node_type(node_type, node_id=node_id)
        if kind is not None:
            return self._resolve_kind_handler(normalized, kind, node_id=node_id)
        if normalized in self._kind_handlers:
            return self._dispatcher_for(normalized)
        handler = self._handlers.get(normalized)
        if handler is None:
            raise UnknownNodeHandlerError(normalized, node_id=node_id)
        return handler

    def get_for_node(
        self,
        node: NodeDefinition,
        *,
        node_id: str | None = None,
    ) -> NodeHandler:
        """Resolve a handler and fail fast when a config kind is invalid."""

        if not isinstance(node, NodeDefinition):
            raise ValidationError(
                "HandlerRegistry.get_for_node expects a NodeDefinition",
                details={"value_type": type(node).__name__},
            )
        raw_kind = node.config.get("kind")
        if raw_kind is None:
            if node.type in self._kind_handlers:
                if node.type in self._default_kinds or node.type in self._handlers:
                    return self._dispatcher_for(node.type)
                raise UnknownNodeKindError(
                    node.type,
                    None,
                    node_id=node.id if node_id is None else node_id,
                    allowed=tuple(sorted(self._kind_handlers[node.type])),
                )
            return self.get(node.type, node_id=node.id if node_id is None else node_id)
        if not isinstance(raw_kind, str):
            raise UnknownNodeKindError(
                node.type,
                raw_kind,
                node_id=node.id if node_id is None else node_id,
                allowed=tuple(sorted(self._kind_handlers.get(node.type, {}))),
            )
        kinds = self._kind_handlers.get(node.type, {})
        if raw_kind not in kinds:
            if node.type in self._handlers:
                return self._handlers[node.type]
            raise UnknownNodeKindError(
                node.type,
                raw_kind,
                node_id=node.id if node_id is None else node_id,
                allowed=tuple(sorted(kinds)),
            )
        return self.get(
            node.type,
            node_id=node.id if node_id is None else node_id,
            kind=raw_kind,
        )

    def __contains__(self, node_type: object) -> bool:
        if not isinstance(node_type, (NodeType, str)):
            return False
        try:
            normalized = _coerce_node_type(node_type)
        except InvalidNodeTypeError:
            return False
        return normalized in self._handlers or normalized in self._kind_handlers

    @property
    def registered_types(self) -> tuple[NodeType, ...]:
        """Return registered node types in deterministic order."""

        node_types = set(self._handlers) | set(self._kind_handlers)
        return tuple(sorted(node_types, key=lambda node_type: node_type.value))

    @property
    def registered_kinds(self) -> Mapping[NodeType, tuple[str, ...]]:
        """Return registered config kinds grouped by node type."""

        return MappingProxyType(
            {
                node_type: tuple(sorted(kinds))
                for node_type, kinds in self._kind_handlers.items()
            }
        )

    @property
    def handlers(self) -> Mapping[NodeType, NodeHandler]:
        """Return a read-only snapshot of registered handlers."""

        snapshot: dict[NodeType, NodeHandler] = dict(self._handlers)
        for node_type in self._kind_handlers:
            if node_type not in snapshot:
                snapshot[node_type] = self._dispatcher_for(node_type)
        return MappingProxyType(snapshot)

"""Adapter from plugin node specifications to FlowForge engine handlers."""

from __future__ import annotations

import copy
import inspect
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from threading import RLock
from typing import Any, Final, TypeAlias

from ..engine.context import ExecutionContext
from ..engine.handlers import NodeHandler
from .errors import (
    PluginConflictError,
    PluginError,
    PluginIncompatibleError,
    PluginManifestError,
    PluginNotFoundError,
)
from .manifest import PLUGIN_NAME_PATTERN, PluginManifest
from .registry import PluginRegistry

SDK_API_VERSION: Final[str] = "1.0"
HOST_FLOWFORGE_VERSION: Final[str] = "0.6.0"

_NODE_TYPE_SUFFIX_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_NODE_TYPE_SEPARATOR = "."


class PluginNodeError(PluginError):
    """Raised when a plugin node specification, parameter, or execution fails."""

    code = "PLUGIN_NODE_ERROR"

    def __init__(
        self,
        message: str,
        *,
        node_type: str | None = None,
        field: str | None = None,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.node_type = node_type
        self.field = field
        self.reason = reason
        merged: dict[str, Any] = dict(details) if details is not None else {}
        if node_type is not None:
            merged["node_type"] = node_type
        if field is not None:
            merged["field"] = field
        if reason is not None:
            merged["reason"] = reason
        super().__init__(message, details=merged)


class PluginNodeConflictError(PluginConflictError):
    """Raised when a plugin node conflicts with an existing catalog entry."""

    def __init__(self, node_type: str, *, plugin_name: str) -> None:
        self.node_type = node_type
        self.plugin_name = plugin_name
        self.name = plugin_name
        PluginError.__init__(
            self,
            f"Node type {node_type!r} for plugin {plugin_name!r} is already registered",
            details={
                "node_type": node_type,
                "name": plugin_name,
                "plugin_name": plugin_name,
            },
        )


@dataclass(frozen=True, slots=True)
class PluginNodeSpec:
    """Declarative metadata and implementation for one plugin-provided node."""

    node_type: str
    display_name: str
    description: str
    parameters_schema: Mapping[str, Any]
    handler: Callable[..., Any]
    _plugin_name: str | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.node_type, str):
            raise PluginNodeError(
                "Plugin node_type must be a string",
                field="node_type",
                reason="invalid_type",
                details={"value_type": type(self.node_type).__name__},
            )
        self._validate_node_type_shape()
        if not isinstance(self.display_name, str) or not self.display_name.strip():
            raise PluginNodeError(
                "Plugin node display_name must be a non-empty string",
                node_type=self.node_type,
                field="display_name",
                reason="invalid_display_name",
                details={"value_type": type(self.display_name).__name__},
            )
        if not isinstance(self.description, str):
            raise PluginNodeError(
                "Plugin node description must be a string",
                node_type=self.node_type,
                field="description",
                reason="invalid_description",
                details={"value_type": type(self.description).__name__},
            )
        self._validate_parameters_schema()
        if not callable(self.handler):
            raise PluginNodeError(
                "Plugin node handler must be callable",
                node_type=self.node_type,
                field="handler",
                reason="invalid_handler",
                details={"value_type": type(self.handler).__name__},
            )
        object.__setattr__(
            self,
            "parameters_schema",
            copy.deepcopy(dict(self.parameters_schema)),
        )

    def _validate_node_type_shape(self) -> None:
        separator_index = self.node_type.find(_NODE_TYPE_SEPARATOR)
        if separator_index <= 0 or separator_index == len(self.node_type) - 1:
            raise PluginNodeError(
                "Plugin node_type must use '<plugin-name>.<node>' format",
                node_type=self.node_type,
                field="node_type",
                reason="invalid_node_type",
                details={"pattern": "<plugin-name>.<node>"},
            )
        plugin_name = self.node_type[:separator_index]
        node_name = self.node_type[separator_index + 1 :]
        if PLUGIN_NAME_PATTERN.fullmatch(plugin_name) is None:
            raise PluginNodeError(
                "Plugin node_type prefix must be a valid plugin name",
                node_type=self.node_type,
                field="node_type",
                reason="invalid_namespace",
                details={
                    "plugin_name": plugin_name,
                    "pattern": PLUGIN_NAME_PATTERN.pattern,
                },
            )
        if _NODE_TYPE_SUFFIX_PATTERN.fullmatch(node_name) is None:
            raise PluginNodeError(
                "Plugin node_type suffix must be lowercase alphanumeric or underscore",
                node_type=self.node_type,
                field="node_type",
                reason="invalid_node_name",
                details={
                    "node_name": node_name,
                    "pattern": _NODE_TYPE_SUFFIX_PATTERN.pattern,
                },
            )

    def _validate_parameters_schema(self) -> None:
        schema = self.parameters_schema
        if not isinstance(schema, Mapping):
            raise PluginNodeError(
                "Plugin node parameters_schema must be a mapping",
                node_type=self.node_type,
                field="parameters_schema",
                reason="invalid_schema",
                details={"value_type": type(schema).__name__},
            )
        if schema.get("type") != "object":
            raise PluginNodeError(
                "Plugin node parameters_schema.type must be 'object'",
                node_type=self.node_type,
                field="parameters_schema.type",
                reason="invalid_schema_type",
                details={"value": repr(schema.get("type"))},
            )
        properties = schema.get("properties")
        if not isinstance(properties, Mapping):
            raise PluginNodeError(
                "Plugin node parameters_schema.properties must be a mapping",
                node_type=self.node_type,
                field="parameters_schema.properties",
                reason="invalid_schema_properties",
                details={"value_type": type(properties).__name__},
            )
        for property_name, property_schema in properties.items():
            if not isinstance(property_name, str):
                raise PluginNodeError(
                    "Plugin node parameters_schema property names must be strings",
                    node_type=self.node_type,
                    field="parameters_schema.properties",
                    reason="invalid_property_name",
                    details={"value_type": type(property_name).__name__},
                )
            if not isinstance(property_schema, Mapping):
                raise PluginNodeError(
                    f"Schema for parameter {property_name!r} must be a mapping",
                    node_type=self.node_type,
                    field=f"parameters_schema.properties.{property_name}",
                    reason="invalid_property_schema",
                    details={"value_type": type(property_schema).__name__},
                )
        required = schema.get("required", [])
        if not isinstance(required, list):
            raise PluginNodeError(
                "Plugin node parameters_schema.required must be a list",
                node_type=self.node_type,
                field="parameters_schema.required",
                reason="invalid_schema_required",
                details={"value_type": type(required).__name__},
            )
        missing: list[str] = []
        invalid_types: list[str] = []
        for item in required:
            if not isinstance(item, str):
                invalid_types.append(type(item).__name__)
            elif item not in properties:
                missing.append(item)
        if invalid_types:
            raise PluginNodeError(
                "Plugin node parameters_schema.required entries must be strings",
                node_type=self.node_type,
                field="parameters_schema.required",
                reason="invalid_required_entry",
                details={"value_types": invalid_types},
            )
        if missing:
            raise PluginNodeError(
                "Plugin node parameters_schema.required references unknown properties",
                node_type=self.node_type,
                field="parameters_schema.required",
                reason="unknown_required_property",
                details={"missing": sorted(missing)},
            )

    def _bind_plugin(self, plugin_name: str) -> PluginNodeSpec:
        if self._plugin_name is not None:
            if self._plugin_name != plugin_name:
                raise PluginNodeError(
                    "Plugin node spec is already bound to another plugin",
                    node_type=self.node_type,
                    field="node_type",
                    reason="namespace_mismatch",
                    details={
                        "expected_namespace": self._plugin_name,
                        "actual_namespace": plugin_name,
                    },
                )
            return self
        if not self.node_type.startswith(f"{plugin_name}."):
            raise PluginNodeError(
                "Plugin node_type must be namespaced under the manifest plugin name",
                node_type=self.node_type,
                field="node_type",
                reason="namespace_mismatch",
                details={
                    "plugin_name": plugin_name,
                    "expected_prefix": f"{plugin_name}.",
                },
            )
        bound = copy.copy(self)
        object.__setattr__(bound, "_plugin_name", plugin_name)
        return bound


@dataclass(frozen=True, slots=True)
class AdaptedPluginNode:
    """A plugin node spec paired with its engine-compatible handler."""

    spec: PluginNodeSpec
    handler: NodeHandler

    @property
    def node_type(self) -> str:
        return self.spec.node_type

    @property
    def display_name(self) -> str:
        return self.spec.display_name

    @property
    def description(self) -> str:
        return self.spec.description

    @property
    def parameters_schema(self) -> Mapping[str, Any]:
        return self.spec.parameters_schema

    def __call__(self, context: ExecutionContext) -> dict[str, Any] | None:
        return self.handler(context)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible metadata entry without embedded code."""

        return {
            "node_type": self.spec.node_type,
            "display_name": self.spec.display_name,
            "description": self.spec.description,
            "parameters_schema": copy.deepcopy(dict(self.spec.parameters_schema)),
        }


AdaptedPluginHandler: TypeAlias = NodeHandler


def _invoke_plugin_handler(
    handler: Callable[..., Any],
    context: ExecutionContext,
    node_type: str,
) -> Any:
    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError):
        return handler(context, context.config)

    signature_parameters = list(signature.parameters.values())
    positional = [
        parameter
        for parameter in signature_parameters
        if parameter.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    keyword_only = [
        parameter
        for parameter in signature_parameters
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY
    ]
    accepts_varargs = any(
        parameter.kind is inspect.Parameter.VAR_POSITIONAL
        for parameter in signature_parameters
    )
    accepts_varkw = any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature_parameters
    )
    params_names = {"params", "parameters", "config"}

    if len(positional) >= 2:
        if positional[0].name in params_names and positional[1].name == "context":
            return handler(context.config, context)
        return handler(context, context.config)
    if len(positional) == 1:
        primary = positional[0]
        keyword_arguments: dict[str, Any] = {}
        for parameter in keyword_only:
            if parameter.name == "context":
                keyword_arguments["context"] = context
            elif parameter.name in params_names:
                keyword_arguments[parameter.name] = context.config
        if primary.name in params_names:
            return handler(context.config, **keyword_arguments)
        return handler(context, **keyword_arguments)
    if accepts_varargs:
        return handler(context, context.config)
    keyword_arguments = {}
    for parameter in keyword_only:
        if parameter.name == "context":
            keyword_arguments["context"] = context
        elif parameter.name in params_names:
            keyword_arguments[parameter.name] = context.config
    if keyword_arguments:
        return handler(**keyword_arguments)
    if accepts_varkw:
        return handler(context=context, params=context.config)
    raise PluginNodeError(
        "Plugin node handler must accept context and/or params",
        node_type=node_type,
        field="handler",
        reason="invalid_handler_signature",
        details={
            "parameters": sorted(
                parameter.name for parameter in signature_parameters
            )
        },
    )


def _type_matches(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value == value
            and value not in (float("inf"), float("-inf"))
        )
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, (list, tuple))
    if expected == "object":
        return isinstance(value, Mapping)
    if expected == "null":
        return value is None
    return False


def _validate_property_value(
    *,
    node_type: str,
    field_name: str,
    value: Any,
    schema: Mapping[str, Any],
) -> None:
    expected = schema.get("type")
    if expected is None:
        return
    if isinstance(expected, str):
        if not _type_matches(value, expected):
            raise PluginNodeError(
                f"Parameter {field_name!r} must be of type {expected}",
                node_type=node_type,
                field=field_name,
                reason="type_mismatch",
                details={
                    "expected": expected,
                    "value_type": type(value).__name__,
                },
            )
        return
    if isinstance(expected, Sequence) and not isinstance(expected, (str, bytes)):
        allowed = [item for item in expected if isinstance(item, str)]
        if not any(_type_matches(value, item) for item in allowed):
            raise PluginNodeError(
                f"Parameter {field_name!r} has an unsupported type",
                node_type=node_type,
                field=field_name,
                reason="type_mismatch",
                details={
                    "expected": allowed,
                    "value_type": type(value).__name__,
                },
            )
        return
    raise PluginNodeError(
        f"Parameter {field_name!r} has an invalid schema type",
        node_type=node_type,
        field=field_name,
        reason="invalid_parameter_schema",
        details={"schema_type": repr(expected)},
    )


def _validate_parameters(
    spec: PluginNodeSpec,
    parameters: Mapping[str, Any],
) -> None:
    schema = spec.parameters_schema
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    for field_name in required:
        if field_name not in parameters:
            raise PluginNodeError(
                f"Missing required parameter {field_name!r}",
                node_type=spec.node_type,
                field=field_name,
                reason="missing_required_parameter",
                details={"required": [field_name]},
            )
    for field_name, value in parameters.items():
        property_schema = properties.get(field_name)
        if property_schema is None:
            if schema.get("additionalProperties", True) is False:
                raise PluginNodeError(
                    f"Unexpected parameter {field_name!r}",
                    node_type=spec.node_type,
                    field=field_name,
                    reason="unexpected_parameter",
                )
            continue
        _validate_property_value(
            node_type=spec.node_type,
            field_name=field_name,
            value=value,
            schema=property_schema,
        )


def _validate_return_value(node_type: str, result: Any) -> dict[str, Any] | None:
    if result is None:
        return None
    if isinstance(result, dict):
        return dict(result)
    raise PluginNodeError(
        "Plugin node handler must return a dict or None",
        node_type=node_type,
        field="return_value",
        reason="invalid_return_type",
        details={"value_type": type(result).__name__},
    )


def _adapt_plugin_node(
    spec: PluginNodeSpec,
) -> NodeHandler:
    def plugin_node_handler(context: ExecutionContext) -> dict[str, Any] | None:
        if not isinstance(context, ExecutionContext):
            raise PluginNodeError(
                "Plugin node handler expects an ExecutionContext",
                node_type=spec.node_type,
                field="context",
                reason="invalid_context",
                details={"value_type": type(context).__name__},
            )
        parameters = dict(context.config)
        _validate_parameters(spec, parameters)
        try:
            result = _invoke_plugin_handler(spec.handler, context, spec.node_type)
        except PluginNodeError:
            raise
        except Exception as exc:
            raise PluginNodeError(
                f"Plugin node {spec.node_type!r} execution failed: {exc}",
                node_type=spec.node_type,
                reason="execution_failed",
                details={
                    "exception_type": type(exc).__name__,
                    "exception_message": str(exc),
                },
            ) from exc
        return _validate_return_value(spec.node_type, result)

    plugin_node_handler.__name__ = f"plugin_node_{spec.node_type.replace('.', '_')}"
    plugin_node_handler.__qualname__ = plugin_node_handler.__name__
    return plugin_node_handler


def adapt_plugin_nodes(
    manifest: PluginManifest,
    specs: Iterable[PluginNodeSpec],
) -> list[AdaptedPluginNode]:
    """Validate plugin specs and adapt them to engine-compatible handlers.

    The adapter returns one :class:`AdaptedPluginNode` per spec so callers can
    retain the plugin metadata alongside the callable handler. Each
    ``AdaptedPluginNode.handler`` follows the engine's
    ``NodeHandler(context: ExecutionContext)`` protocol, validates required
    parameters and declared primitive types, wraps execution failures in
    :class:`PluginNodeError` with the original exception as ``__cause__``, and
    rejects return values other than ``dict`` or ``None``.
    """

    if not isinstance(manifest, PluginManifest):
        raise PluginManifestError(
            "adapt_plugin_nodes expects a PluginManifest",
            field="manifest",
            reason="invalid_type",
            details={"value_type": type(manifest).__name__},
        )
    if isinstance(specs, (str, bytes, bytearray, Mapping)):
        raise PluginNodeError(
            "Plugin node specs must be an iterable of PluginNodeSpec objects",
            field="specs",
            reason="invalid_type",
            details={"value_type": type(specs).__name__},
        )
    try:
        spec_list = list(specs)
    except TypeError as exc:
        raise PluginNodeError(
            "Plugin node specs must be iterable",
            field="specs",
            reason="invalid_type",
            details={"value_type": type(specs).__name__},
        ) from exc
    adapted: list[AdaptedPluginNode] = []
    seen: set[str] = set()
    for spec in spec_list:
        if not isinstance(spec, PluginNodeSpec):
            raise PluginNodeError(
                "Plugin node specs must contain PluginNodeSpec objects",
                field="specs",
                reason="invalid_type",
                details={"value_type": type(spec).__name__},
            )
        bound = spec._bind_plugin(manifest.name)
        if bound.node_type in seen:
            raise PluginNodeConflictError(
                bound.node_type,
                plugin_name=manifest.name,
            )
        seen.add(bound.node_type)
        adapted.append(AdaptedPluginNode(spec=bound, handler=_adapt_plugin_node(bound)))
    return adapted


def _catalog_entry_list(
    catalog: object,
) -> Iterable[object]:
    if isinstance(catalog, PluginNodeCatalog):
        return catalog.list()
    if isinstance(catalog, Mapping):
        return catalog.items()
    list_method = getattr(catalog, "list", None)
    if callable(list_method):
        return list_method()
    return catalog  # type: ignore[return-value]


def _entry_node_type(entry: object) -> str | None:
    if isinstance(entry, tuple) and len(entry) == 2:
        key = entry[0]
        return key if isinstance(key, str) else None
    if isinstance(entry, str):
        return entry
    key = getattr(entry, "key", None)
    if isinstance(key, str):
        return key
    node_type = getattr(entry, "node_type", None)
    if isinstance(node_type, str):
        return node_type
    return None


def _catalog_has(node_catalog_or_equivalent: object, node_type: str) -> bool:
    if isinstance(node_catalog_or_equivalent, PluginNodeCatalog):
        return node_catalog_or_equivalent.contains(node_type)
    if isinstance(node_catalog_or_equivalent, Mapping):
        return node_type in node_catalog_or_equivalent
    get_method = getattr(node_catalog_or_equivalent, "get", None)
    if callable(get_method):
        try:
            return get_method(node_type) is not None
        except (KeyError, PluginNotFoundError):
            return False
    contains = getattr(node_catalog_or_equivalent, "__contains__", None)
    if callable(contains):
        try:
            return bool(contains(node_type))
        except TypeError:
            pass
    try:
        return any(
            _entry_node_type(entry) == node_type
            for entry in _catalog_entry_list(node_catalog_or_equivalent)
        )
    except TypeError:
        return False


def _catalog_add(
    node_catalog_or_equivalent: object,
    adapted: AdaptedPluginNode,
    *,
    plugin_name: str,
) -> None:
    if isinstance(node_catalog_or_equivalent, Mapping):
        raise PluginNodeError(
            "A read-only mapping cannot be used as a plugin node catalog",
            field="node_catalog",
            reason="invalid_catalog",
        )
    register = getattr(node_catalog_or_equivalent, "register", None)
    if not callable(register):
        raise PluginNodeError(
            "Plugin node catalog must expose a callable register(entry) method",
            field="node_catalog",
            reason="invalid_catalog",
            details={"value_type": type(node_catalog_or_equivalent).__name__},
        )
    try:
        register(adapted)
    except TypeError:
        try:
            register(adapted.node_type, adapted)
        except TypeError:
            register(adapted.node_type, adapted.handler, plugin_name=plugin_name)


def _catalog_remove(
    node_catalog_or_equivalent: object,
    node_type: str,
) -> None:
    for method_name in ("unregister", "remove"):
        method = getattr(node_catalog_or_equivalent, method_name, None)
        if callable(method):
            method(node_type)
            return
    pop = getattr(node_catalog_or_equivalent, "pop", None)
    if callable(pop):
        pop(node_type, None)


class PluginNodeCatalog:
    """Thread-safe catalog for externally registered plugin node metadata.

    FlowForge's built-in :func:`flowforge.nodes.node_catalog` returns immutable
    ``NodeSpec`` entries keyed by the fixed ``(NodeType, kind)`` pair and has no
    external registration API. Plugin node types are strings such as
    ``"my-plugin.echo"``, so this separate catalog stores adapted entries and
    can be merged by upper layers or supplied directly to
    :func:`register_plugin_nodes`.
    """

    def __init__(self) -> None:
        self._lock = RLock()
        self._entries: dict[str, AdaptedPluginNode] = {}
        self._owners: dict[str, str] = {}

    def register(
        self,
        entry: AdaptedPluginNode | PluginNodeSpec,
    ) -> AdaptedPluginNode:
        """Register one adapted plugin node or raise ``PluginConflictError``."""

        if isinstance(entry, PluginNodeSpec):
            plugin_name = entry._plugin_name or entry.node_type.split(".", 1)[0]
            bound = entry._bind_plugin(plugin_name)
            entry = AdaptedPluginNode(
                spec=bound,
                handler=_adapt_plugin_node(bound),
            )
        if not isinstance(entry, AdaptedPluginNode):
            raise PluginNodeError(
                "PluginNodeCatalog.register expects an AdaptedPluginNode or PluginNodeSpec",
                field="entry",
                reason="invalid_type",
                details={"value_type": type(entry).__name__},
            )
        if not callable(entry.handler):
            raise PluginNodeError(
                "Plugin node handler must be callable",
                node_type=entry.node_type,
                field="handler",
                reason="invalid_handler",
                details={"value_type": type(entry.handler).__name__},
            )
        with self._lock:
            if entry.node_type in self._entries:
                raise PluginNodeConflictError(
                    entry.node_type,
                    plugin_name=self._owners.get(entry.node_type, "<unknown>"),
                )
            self._entries[entry.node_type] = entry
            self._owners[entry.node_type] = entry.spec._plugin_name or "<unknown>"
        return entry

    def unregister(self, node_type: str) -> AdaptedPluginNode:
        """Remove and return one catalog entry."""

        with self._lock:
            entry = self._entries.pop(node_type, None)
            if entry is None:
                raise PluginNodeError(
                    f"Plugin node {node_type!r} is not registered",
                    node_type=node_type,
                    field="node_type",
                    reason="not_found",
                )
            self._owners.pop(node_type, None)
            return entry

    def get(self, node_type: str) -> AdaptedPluginNode | None:
        """Return one entry or ``None``."""

        with self._lock:
            return self._entries.get(node_type)

    def contains(self, node_type: str) -> bool:
        """Return whether a node type is present."""

        with self._lock:
            return node_type in self._entries

    def list(self) -> list[AdaptedPluginNode]:
        """Return registered entries ordered by node type."""

        with self._lock:
            return [self._entries[key] for key in sorted(self._entries)]

    def __contains__(self, node_type: object) -> bool:
        return isinstance(node_type, str) and self.contains(node_type)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def _validate_plugin_registration(
    registry: PluginRegistry,
    manifest: PluginManifest,
    *,
    flowforge_version: str | None,
    sdk_api_version: str,
) -> None:
    if not isinstance(registry, PluginRegistry):
        raise PluginError(
            "register_plugin_nodes expects a PluginRegistry",
            details={"value_type": type(registry).__name__},
        )
    if not isinstance(manifest, PluginManifest):
        raise PluginManifestError(
            "register_plugin_nodes expects a PluginManifest",
            field="manifest",
            reason="invalid_type",
            details={"value_type": type(manifest).__name__},
        )
    host_version = (
        HOST_FLOWFORGE_VERSION
        if flowforge_version is None
        else flowforge_version
    )
    if not manifest.is_compatible(host_version, sdk_api_version):
        raise PluginIncompatibleError(
            manifest.name,
            reason="incompatible_with_host",
            flowforge_version=host_version,
            sdk_api_version=sdk_api_version,
            plugin_api_version=manifest.api_version,
            min_flowforge_version=manifest.min_flowforge_version,
        )
    registry.get(manifest.name)
    enabled_names = {item.name for item in registry.list_enabled()}
    if manifest.name not in enabled_names:
        raise PluginIncompatibleError(
            manifest.name,
            reason="plugin_disabled",
        )


def register_plugin_nodes(
    registry: PluginRegistry,
    node_catalog_or_equivalent: PluginNodeCatalog | object,
    manifest: PluginManifest,
    specs: Iterable[PluginNodeSpec],
    *,
    flowforge_version: str | None = None,
    sdk_api_version: str = SDK_API_VERSION,
) -> list[AdaptedPluginNode]:
    """Validate, adapt, and atomically register plugin nodes.

    Registration verifies manifest compatibility, that the plugin is registered
    and enabled in ``registry``, and that every adapted node is conflict-free
    with the target catalog. Any failure rolls back nodes registered during
    this call, so callers never observe a partially registered plugin.
    """

    _validate_plugin_registration(
        registry,
        manifest,
        flowforge_version=flowforge_version,
        sdk_api_version=sdk_api_version,
    )
    adapted = adapt_plugin_nodes(
        manifest,
        specs,
    )
    for entry in adapted:
        if _catalog_has(node_catalog_or_equivalent, entry.node_type):
            raise PluginNodeConflictError(
                entry.node_type,
                plugin_name=manifest.name,
            )
    attempted: list[AdaptedPluginNode] = []
    try:
        for entry in adapted:
            attempted.append(entry)
            _catalog_add(
                node_catalog_or_equivalent,
                entry,
                plugin_name=manifest.name,
            )
    except Exception as exc:
        for entry in reversed(attempted):
            try:
                _catalog_remove(node_catalog_or_equivalent, entry.node_type)
            except Exception:
                pass
        if isinstance(exc, PluginError):
            raise
        if isinstance(exc, (ValueError, TypeError, KeyError)):
            raise PluginNodeConflictError(
                attempted[-1].node_type,
                plugin_name=manifest.name,
            ) from exc
        raise PluginNodeError(
            f"Failed to register plugin node {attempted[-1].node_type!r}: {exc}",
            node_type=attempted[-1].node_type,
            reason="registration_failed",
            details={"exception_type": type(exc).__name__},
        ) from exc
    return attempted


__all__ = [
    "AdaptedPluginHandler",
    "AdaptedPluginNode",
    "HOST_FLOWFORGE_VERSION",
    "PluginNodeCatalog",
    "PluginNodeConflictError",
    "PluginNodeError",
    "PluginNodeSpec",
    "SDK_API_VERSION",
    "adapt_plugin_nodes",
    "register_plugin_nodes",
]

"""Structured errors raised by the FlowForge plugin SDK."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..domain.errors import FlowForgeError


class PluginError(FlowForgeError):
    """Base class for plugin SDK failures."""

    code = "PLUGIN_ERROR"


class PluginManifestError(PluginError, ValueError):
    """Raised when a plugin manifest fails validation."""

    code = "PLUGIN_MANIFEST_ERROR"

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.field = field
        self.reason = reason
        merged: dict[str, Any] = dict(details) if details is not None else {}
        if field is not None:
            merged["field"] = field
        if reason is not None:
            merged["reason"] = reason
        super().__init__(message, details=merged)


class PluginConflictError(PluginError):
    """Raised when registering a plugin whose name is already registered."""

    code = "PLUGIN_CONFLICT"

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(
            f"Plugin {name!r} is already registered",
            details={"name": name},
        )


class PluginNotFoundError(PluginError):
    """Raised when a plugin name is not present in the registry."""

    code = "PLUGIN_NOT_FOUND"

    def __init__(self, name: object) -> None:
        self.name = name
        name_detail = name if isinstance(name, str) else repr(name)
        super().__init__(
            f"Plugin {name!r} was not found",
            details={"name": name_detail},
        )


class PluginIncompatibleError(PluginError):
    """Raised when a plugin is incompatible with the host FlowForge SDK."""

    code = "PLUGIN_INCOMPATIBLE"

    def __init__(
        self,
        name: str,
        *,
        reason: str = "incompatible",
        flowforge_version: str | None = None,
        sdk_api_version: str | None = None,
        plugin_api_version: str | None = None,
        min_flowforge_version: str | None = None,
    ) -> None:
        self.name = name
        self.reason = reason
        details: dict[str, Any] = {"name": name, "reason": reason}
        if flowforge_version is not None:
            details["flowforge_version"] = flowforge_version
        if sdk_api_version is not None:
            details["sdk_api_version"] = sdk_api_version
        if plugin_api_version is not None:
            details["plugin_api_version"] = plugin_api_version
        if min_flowforge_version is not None:
            details["min_flowforge_version"] = min_flowforge_version
        super().__init__(
            f"Plugin {name!r} is incompatible with FlowForge: {reason}",
            details=details,
        )


__all__ = [
    "PluginConflictError",
    "PluginError",
    "PluginIncompatibleError",
    "PluginManifestError",
    "PluginNotFoundError",
]

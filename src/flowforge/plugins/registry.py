"""In-memory plugin registry and entry-point discovery."""

from __future__ import annotations

import importlib.metadata
from collections.abc import Mapping
from dataclasses import dataclass
from threading import RLock
from typing import Any, NamedTuple

from .errors import PluginConflictError, PluginManifestError, PluginNotFoundError
from .manifest import PluginManifest


@dataclass(frozen=True, slots=True)
class PluginDiscoveryError:
    """A non-fatal error encountered while loading one entry point."""

    name: str
    value: str
    error_type: str
    message: str

    @property
    def entry_point(self) -> str:
        return self.name

    @property
    def error(self) -> str:
        return self.message


class PluginDiscoveryResult(NamedTuple):
    """Successful discovered manifests and per-entry-point failures."""

    discovered: list[PluginManifest]
    errors: list[PluginDiscoveryError]

    @property
    def plugins(self) -> list[PluginManifest]:
        return self.discovered


def _coerce_loaded_plugin(loaded: object) -> tuple[PluginManifest, Any]:
    if isinstance(loaded, PluginManifest):
        return loaded, None
    if isinstance(loaded, Mapping):
        return PluginManifest.from_dict(loaded), None
    if isinstance(loaded, tuple) and len(loaded) == 2:
        manifest_source, handler = loaded
        if isinstance(manifest_source, PluginManifest):
            return manifest_source, handler
        if isinstance(manifest_source, Mapping):
            return PluginManifest.from_dict(manifest_source), handler
    manifest_source = getattr(loaded, "manifest", None)
    if manifest_source is not None:
        if callable(manifest_source) and not isinstance(manifest_source, Mapping):
            manifest_source = manifest_source()
        if isinstance(manifest_source, PluginManifest):
            manifest = manifest_source
        elif isinstance(manifest_source, Mapping):
            manifest = PluginManifest.from_dict(manifest_source)
        else:
            raise PluginManifestError(
                "Entry point manifest attribute must be a PluginManifest or mapping",
                field="manifest",
                reason="invalid_type",
                details={"value_type": type(manifest_source).__name__},
            )
        handler = getattr(loaded, "handler", None)
        if handler is None and callable(loaded):
            handler = loaded
        return manifest, handler
    raise PluginManifestError(
        "Plugin entry point must expose a PluginManifest or manifest mapping",
        field="manifest",
        reason="missing_manifest",
        details={"loaded_type": type(loaded).__name__},
    )


class PluginRegistry:
    """Thread-safe registry for validated plugin manifests and handlers."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._manifests: dict[str, PluginManifest] = {}
        self._handlers: dict[str, Any] = {}
        self._enabled: set[str] = set()

    def register(
        self,
        manifest: PluginManifest,
        handler: Any = None,
    ) -> PluginManifest:
        """Register a plugin and reject duplicate names."""

        if not isinstance(manifest, PluginManifest):
            raise PluginManifestError(
                "PluginRegistry.register expects a PluginManifest",
                field="manifest",
                reason="invalid_type",
                details={"value_type": type(manifest).__name__},
            )
        with self._lock:
            if manifest.name in self._manifests:
                raise PluginConflictError(manifest.name)
            self._manifests[manifest.name] = manifest
            self._handlers[manifest.name] = handler
            self._enabled.add(manifest.name)
        return manifest

    def get(self, name: str) -> PluginManifest:
        """Return a registered manifest or raise :class:`PluginNotFoundError`."""

        with self._lock:
            manifest = self._manifests.get(name) if isinstance(name, str) else None
            if manifest is None:
                raise PluginNotFoundError(name)
            return manifest

    def list(self) -> list[PluginManifest]:
        """Return all registered manifests ordered by plugin name."""

        with self._lock:
            return sorted(self._manifests.values(), key=lambda item: item.name)

    def unregister(self, name: str) -> PluginManifest:
        """Remove and return a registered manifest."""

        with self._lock:
            manifest = self._manifests.pop(name, None) if isinstance(name, str) else None
            if manifest is None:
                raise PluginNotFoundError(name)
            self._handlers.pop(manifest.name, None)
            self._enabled.discard(manifest.name)
            return manifest

    def enable(self, name: str) -> PluginManifest:
        """Mark a registered plugin as enabled."""

        return self._set_enabled(name, enabled=True)

    def disable(self, name: str) -> PluginManifest:
        """Mark a registered plugin as disabled."""

        return self._set_enabled(name, enabled=False)

    def list_enabled(self) -> list[PluginManifest]:
        """Return enabled manifests ordered by plugin name."""

        with self._lock:
            return sorted(
                (self._manifests[name] for name in self._enabled),
                key=lambda item: item.name,
            )

    def get_handler(self, name: str) -> Any:
        """Return the handler associated with a registered plugin."""

        with self._lock:
            if not isinstance(name, str) or name not in self._manifests:
                raise PluginNotFoundError(name)
            return self._handlers[name]

    def discover_entry_points(
        self,
        group: str = "flowforge.plugins",
    ) -> PluginDiscoveryResult:
        """Discover and register plugins from ``importlib.metadata`` entry points."""

        entry_points = importlib.metadata.entry_points(group=group)
        if isinstance(entry_points, Mapping):
            entry_points = entry_points.get(group, ())
        discovered: list[PluginManifest] = []
        errors: list[PluginDiscoveryError] = []
        for entry_point in entry_points:
            raw_name = getattr(entry_point, "name", None)
            raw_value = getattr(entry_point, "value", None)
            name = raw_name if isinstance(raw_name, str) else "<unknown>"
            value = raw_value if isinstance(raw_value, str) else ""
            try:
                loaded = entry_point.load()
                manifest, handler = _coerce_loaded_plugin(loaded)
                discovered.append(self.register(manifest, handler))
            except Exception as exc:
                errors.append(
                    PluginDiscoveryError(
                        name=name,
                        value=value,
                        error_type=type(exc).__name__,
                        message=str(exc),
                    )
                )
        discovered.sort(key=lambda item: item.name)
        return PluginDiscoveryResult(discovered=discovered, errors=errors)

    def _set_enabled(self, name: str, *, enabled: bool) -> PluginManifest:
        with self._lock:
            manifest = self._manifests.get(name) if isinstance(name, str) else None
            if manifest is None:
                raise PluginNotFoundError(name)
            if enabled:
                self._enabled.add(manifest.name)
            else:
                self._enabled.discard(manifest.name)
            return manifest

    def __len__(self) -> int:
        with self._lock:
            return len(self._manifests)


__all__ = [
    "PluginDiscoveryError",
    "PluginDiscoveryResult",
    "PluginRegistry",
]

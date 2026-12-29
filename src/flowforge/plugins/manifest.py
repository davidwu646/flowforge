"""Validation and compatibility checks for plugin manifests."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .errors import PluginManifestError

PLUGIN_NAME_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SEMVER_PATTERN = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
API_VERSION_PATTERN = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)$")
ENTRY_POINT_PATTERN = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:"
    r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$"
)
KNOWN_CAPABILITIES = frozenset(
    {"network", "filesystem", "credentials", "subprocess", "scheduler"}
)

_REQUIRED_FIELDS = (
    "name",
    "version",
    "api_version",
    "description",
    "author",
    "entry_point",
)
_KNOWN_FIELDS = frozenset(
    (*_REQUIRED_FIELDS, "capabilities", "min_flowforge_version")
)


@dataclass(frozen=True, slots=True)
class _SemVer:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] | None = None


def _detail_value(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return repr(value)


def _parse_semver(value: object, *, field_name: str) -> _SemVer:
    if not isinstance(value, str):
        raise PluginManifestError(
            f"Plugin manifest {field_name} must be a semantic version string",
            field=field_name,
            reason="invalid_semver",
            details={"value_type": type(value).__name__},
        )
    match = SEMVER_PATTERN.fullmatch(value)
    if match is None:
        raise PluginManifestError(
            f"Plugin manifest {field_name} must be a semantic version",
            field=field_name,
            reason="invalid_semver",
            details={"value": value, "pattern": SEMVER_PATTERN.pattern},
        )
    prerelease = match.group(4)
    return _SemVer(
        major=int(match.group(1)),
        minor=int(match.group(2)),
        patch=int(match.group(3)),
        prerelease=tuple(prerelease.split(".")) if prerelease is not None else None,
    )


def _semver_key(
    version: _SemVer,
) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
    if version.prerelease is None:
        return (version.major, version.minor, version.patch, 1, ())
    prerelease_key: tuple[tuple[int, int | str], ...] = tuple(
        (0, int(identifier)) if identifier.isdigit() else (1, identifier)
        for identifier in version.prerelease
    )
    return (version.major, version.minor, version.patch, 0, prerelease_key)


def _parse_api_version(value: object, *, field_name: str) -> int:
    if not isinstance(value, str) or API_VERSION_PATTERN.fullmatch(value) is None:
        raise PluginManifestError(
            f"Plugin SDK API version must use MAJOR.MINOR format ({field_name})",
            field=field_name,
            reason="invalid_api_version",
            details={
                "value": _detail_value(value),
                "pattern": API_VERSION_PATTERN.pattern,
            },
        )
    return int(value.split(".", 1)[0])


def _normalize_capabilities(value: object) -> frozenset[str]:
    if isinstance(value, (str, bytes, bytearray, Mapping)):
        raise PluginManifestError(
            "Plugin manifest capabilities must be a collection of known capability names",
            field="capabilities",
            reason="invalid_type",
            details={"value_type": type(value).__name__},
        )
    try:
        items = list(value)  # type: ignore[arg-type]
    except TypeError as exc:
        raise PluginManifestError(
            "Plugin manifest capabilities must be a collection of known capability names",
            field="capabilities",
            reason="invalid_type",
            details={"value_type": type(value).__name__},
        ) from exc
    invalid_types = [item for item in items if not isinstance(item, str)]
    if invalid_types:
        raise PluginManifestError(
            "Plugin manifest capabilities must contain strings only",
            field="capabilities",
            reason="invalid_capability",
            details={
                "invalid_values": [_detail_value(item) for item in invalid_types],
                "allowed": sorted(KNOWN_CAPABILITIES),
            },
        )
    normalized = frozenset(items)
    unknown = sorted(normalized - KNOWN_CAPABILITIES)
    if unknown:
        raise PluginManifestError(
            f"Plugin manifest declares unknown capabilities: {', '.join(unknown)}",
            field="capabilities",
            reason="unknown_capability",
            details={"unknown": unknown, "allowed": sorted(KNOWN_CAPABILITIES)},
        )
    return normalized


@dataclass(frozen=True, slots=True)
class PluginManifest:
    """Immutable validated metadata describing one FlowForge plugin."""

    name: str
    version: str
    api_version: str
    description: str
    author: str
    entry_point: str
    capabilities: frozenset[str] = field(default_factory=frozenset)
    min_flowforge_version: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or PLUGIN_NAME_PATTERN.fullmatch(self.name) is None:
            raise PluginManifestError(
                "Plugin manifest name must contain lowercase letters, digits, and hyphens",
                field="name",
                reason="invalid_name",
                details={
                    "value": _detail_value(self.name),
                    "pattern": PLUGIN_NAME_PATTERN.pattern,
                },
            )
        _parse_semver(self.version, field_name="version")
        _parse_api_version(self.api_version, field_name="api_version")
        for field_name in ("description", "author"):
            value = getattr(self, field_name)
            if not isinstance(value, str):
                raise PluginManifestError(
                    f"Plugin manifest {field_name} must be a string",
                    field=field_name,
                    reason="invalid_type",
                    details={"value_type": type(value).__name__},
                )
        if (
            not isinstance(self.entry_point, str)
            or ENTRY_POINT_PATTERN.fullmatch(self.entry_point) is None
        ):
            raise PluginManifestError(
                "Plugin manifest entry_point must use 'module:attr' format",
                field="entry_point",
                reason="invalid_entry_point",
                details={
                    "value": _detail_value(self.entry_point),
                    "pattern": ENTRY_POINT_PATTERN.pattern,
                },
            )
        object.__setattr__(
            self,
            "capabilities",
            _normalize_capabilities(self.capabilities),
        )
        if self.min_flowforge_version is not None:
            _parse_semver(
                self.min_flowforge_version,
                field_name="min_flowforge_version",
            )

    def is_compatible(self, flowforge_version: str, sdk_api_version: str) -> bool:
        """Return whether this plugin supports the host and SDK API versions."""

        current_version = _parse_semver(
            flowforge_version,
            field_name="flowforge_version",
        )
        manifest_api_major = _parse_api_version(
            self.api_version,
            field_name="api_version",
        )
        sdk_api_major = _parse_api_version(
            sdk_api_version,
            field_name="sdk_api_version",
        )
        if manifest_api_major != sdk_api_major:
            return False
        if self.min_flowforge_version is None:
            return True
        minimum_version = _parse_semver(
            self.min_flowforge_version,
            field_name="min_flowforge_version",
        )
        return _semver_key(current_version) >= _semver_key(minimum_version)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible manifest representation."""

        return {
            "name": self.name,
            "version": self.version,
            "api_version": self.api_version,
            "description": self.description,
            "author": self.author,
            "entry_point": self.entry_point,
            "capabilities": sorted(self.capabilities),
            "min_flowforge_version": self.min_flowforge_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PluginManifest:
        """Build and validate a manifest from a mapping payload."""

        if not isinstance(data, Mapping):
            raise PluginManifestError(
                "Plugin manifest payload must be a mapping",
                field="manifest",
                reason="invalid_type",
                details={"value_type": type(data).__name__},
            )
        for key in data:
            if not isinstance(key, str):
                raise PluginManifestError(
                    "Plugin manifest payload contains a non-string field name",
                    field="manifest",
                    reason="invalid_field_name",
                    details={"field_type": type(key).__name__},
                )
        unknown = sorted(set(data) - _KNOWN_FIELDS)
        if unknown:
            raise PluginManifestError(
                f"Plugin manifest contains unknown field(s): {', '.join(unknown)}",
                field=unknown[0],
                reason="unknown_field",
                details={"unknown_fields": unknown},
            )
        for field_name in _REQUIRED_FIELDS:
            if field_name not in data:
                raise PluginManifestError(
                    f"Plugin manifest is missing required field {field_name!r}",
                    field=field_name,
                    reason="missing",
                    details={"missing_fields": [field_name]},
                )
        return cls(
            name=data["name"],
            version=data["version"],
            api_version=data["api_version"],
            description=data["description"],
            author=data["author"],
            entry_point=data["entry_point"],
            capabilities=data.get("capabilities", frozenset()),
            min_flowforge_version=data.get("min_flowforge_version"),
        )


__all__ = [
    "API_VERSION_PATTERN",
    "ENTRY_POINT_PATTERN",
    "KNOWN_CAPABILITIES",
    "PLUGIN_NAME_PATTERN",
    "PluginManifest",
    "SEMVER_PATTERN",
]

"""Least-privilege capability permission policy for the FlowForge plugin SDK."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final

from .errors import PluginError, PluginManifestError
from .manifest import KNOWN_CAPABILITIES, PluginManifest


class CapabilityRiskLevel(StrEnum):
    """Risk level assigned to a plugin capability."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


RiskLevel = CapabilityRiskLevel


@dataclass(frozen=True, slots=True)
class CapabilityRisk:
    """Risk classification and human-readable explanation for one capability."""

    level: CapabilityRiskLevel
    description: str
    capability: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.level, CapabilityRiskLevel):
            if isinstance(self.level, str):
                try:
                    level = CapabilityRiskLevel(self.level)
                except ValueError as exc:
                    raise ValueError(
                        "CapabilityRisk.level must be one of: low, medium, high"
                    ) from exc
                object.__setattr__(self, "level", level)
            else:
                raise TypeError(
                    "CapabilityRisk.level must be a CapabilityRiskLevel or string"
                )
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("CapabilityRisk.description must be a non-empty string")

    @property
    def risk(self) -> CapabilityRiskLevel:
        """Return the capability risk level."""

        return self.level

    @property
    def risk_level(self) -> CapabilityRiskLevel:
        """Return the capability risk level."""

        return self.level

    @property
    def requires_explicit_grant(self) -> bool:
        """Return whether the capability requires an explicit per-plugin grant."""

        return self.level is CapabilityRiskLevel.HIGH

    def to_dict(self) -> dict[str, str]:
        """Return a JSON-compatible representation of the risk classification."""

        return {
            "capability": self.capability,
            "level": self.level.value,
            "description": self.description,
        }


CapabilityRiskInfo = CapabilityRisk

CAPABILITY_RISKS: Final[Mapping[str, CapabilityRisk]] = MappingProxyType(
    {
        "network": CapabilityRisk(
            level=CapabilityRiskLevel.MEDIUM,
            description="Exchange data with external hosts over network connections.",
            capability="network",
        ),
        "filesystem": CapabilityRisk(
            level=CapabilityRiskLevel.MEDIUM,
            description="Read or write files and directories on the host filesystem.",
            capability="filesystem",
        ),
        "credentials": CapabilityRisk(
            level=CapabilityRiskLevel.HIGH,
            description="Access stored credentials, secrets, or authentication material.",
            capability="credentials",
        ),
        "subprocess": CapabilityRisk(
            level=CapabilityRiskLevel.HIGH,
            description="Spawn or control operating-system subprocesses.",
            capability="subprocess",
        ),
        "scheduler": CapabilityRisk(
            level=CapabilityRiskLevel.LOW,
            description="Read or modify workflow scheduling metadata.",
            capability="scheduler",
        ),
    }
)

if frozenset(CAPABILITY_RISKS) != KNOWN_CAPABILITIES:
    raise RuntimeError(
        "CAPABILITY_RISKS must define a risk classification for every known capability"
    )

CAPABILITY_RISK_LEVELS: Final[Mapping[str, CapabilityRiskLevel]] = MappingProxyType(
    {name: risk.level for name, risk in CAPABILITY_RISKS.items()}
)

REASON_PLUGIN_GRANT: Final[str] = "plugin_grant"
REASON_GLOBAL_GRANT: Final[str] = "global_grant"
REASON_DEFAULT_ALLOW: Final[str] = "default_allow"
REASON_DEFAULT_DENY: Final[str] = "default_deny"
REASON_EXPLICIT_DENY: Final[str] = "explicit_deny"
REASON_HIGH_RISK_REQUIRES_EXPLICIT_GRANT: Final[str] = (
    "high_risk_requires_explicit_grant"
)
REASON_UNKNOWN_CAPABILITY: Final[str] = "unknown_capability"


class PluginPermissionError(PluginError, ValueError):
    """Raised when permission policy input or configuration is invalid."""

    code = "PLUGIN_PERMISSION_ERROR"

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


PluginPermissionPolicyError = PluginPermissionError


@dataclass(frozen=True, slots=True)
class PermissionDecision:
    """Structured result of evaluating one plugin capability request."""

    allowed: bool
    plugin: str
    capability: str
    reason: str
    message: str

    @property
    def reason_code(self) -> str:
        """Return the machine-readable permission reason code."""

        return self.reason

    @property
    def explanation(self) -> str:
        """Return the human-readable explanation for this decision."""

        return self.message

    @property
    def risk(self) -> CapabilityRisk | None:
        """Return the risk classification for the requested capability, if known."""

        return CAPABILITY_RISKS.get(self.capability)

    def __bool__(self) -> bool:
        return self.allowed

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the decision."""

        return {
            "allowed": self.allowed,
            "plugin": self.plugin,
            "capability": self.capability,
            "reason": self.reason,
            "message": self.message,
        }


class PluginPermissionDenied(PluginError):
    """Raised when a plugin is denied a capability by a permission policy."""

    code = "PLUGIN_PERMISSION_DENIED"

    def __init__(
        self,
        decision: PermissionDecision,
        *,
        message: str | None = None,
    ) -> None:
        if not isinstance(decision, PermissionDecision):
            raise TypeError(
                "PluginPermissionDenied requires a PermissionDecision instance"
            )
        self.decision = decision
        self.plugin = decision.plugin
        self.capability = decision.capability
        self.allowed = decision.allowed
        self.reason = decision.reason
        if message is None:
            message = (
                f"Plugin {decision.plugin!r} is denied capability "
                f"{decision.capability!r} ({decision.reason}): {decision.message}"
            )
        super().__init__(
            message,
            details={
                "allowed": decision.allowed,
                "plugin": decision.plugin,
                "capability": decision.capability,
                "reason": decision.reason,
                "message": decision.message,
                "decision": decision.to_dict(),
            },
        )


def _detail_value(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return repr(value)


def _validate_plugin_name(plugin: object, *, field: str = "plugin") -> str:
    if not isinstance(plugin, str) or not plugin.strip():
        raise PluginPermissionError(
            f"Permission policy {field} must be a non-empty string",
            field=field,
            reason="invalid_plugin_name",
            details={
                "value": _detail_value(plugin),
                "value_type": type(plugin).__name__,
            },
        )
    return plugin


def _validate_bool(value: object, *, field: str) -> bool:
    if not isinstance(value, bool):
        raise PluginPermissionError(
            f"Permission policy {field} must be a boolean",
            field=field,
            reason="invalid_type",
            details={"value_type": type(value).__name__},
        )
    return value


def _normalize_capability_collection(
    value: object,
    *,
    field: str,
) -> frozenset[str]:
    if isinstance(value, (str, bytes, bytearray, Mapping)):
        raise PluginPermissionError(
            f"Permission policy {field} must be a collection of capability names",
            field=field,
            reason="invalid_type",
            details={"value_type": type(value).__name__},
        )
    try:
        items = list(value)  # type: ignore[arg-type]
    except TypeError as exc:
        raise PluginPermissionError(
            f"Permission policy {field} must be a collection of capability names",
            field=field,
            reason="invalid_type",
            details={"value_type": type(value).__name__},
        ) from exc
    invalid_types = [item for item in items if not isinstance(item, str)]
    if invalid_types:
        raise PluginPermissionError(
            f"Permission policy {field} must contain capability name strings only",
            field=field,
            reason="invalid_capability",
            details={
                "invalid_values": [_detail_value(item) for item in invalid_types],
                "allowed": sorted(KNOWN_CAPABILITIES),
            },
        )
    normalized = frozenset(items)
    unknown = sorted(normalized - KNOWN_CAPABILITIES)
    if unknown:
        raise PluginPermissionError(
            f"Permission policy {field} contains unknown capability name(s): "
            f"{', '.join(unknown)}; known capabilities are: "
            f"{', '.join(sorted(KNOWN_CAPABILITIES))}",
            field=field,
            reason="unknown_capability",
            details={
                "unknown": unknown,
                "allowed": sorted(KNOWN_CAPABILITIES),
            },
        )
    return normalized


def _normalize_plugin_capabilities(
    value: object,
    *,
    field: str,
) -> Mapping[str, frozenset[str]]:
    if not isinstance(value, Mapping):
        raise PluginPermissionError(
            f"Permission policy {field} must be a mapping of plugin names to "
            "capability collections",
            field=field,
            reason="invalid_type",
            details={"value_type": type(value).__name__},
        )
    normalized: dict[str, frozenset[str]] = {}
    for plugin, capabilities in value.items():
        validated_plugin = _validate_plugin_name(plugin, field=field)
        try:
            normalized[validated_plugin] = _normalize_capability_collection(
                capabilities,
                field=field,
            )
        except PluginPermissionError as exc:
            raise PluginPermissionError(
                f"Permission policy {field}[{validated_plugin!r}] is invalid: "
                f"{exc.message}",
                field=field,
                reason=exc.reason,
                details={**exc.details, "field": field, "plugin": validated_plugin},
            ) from exc
    return MappingProxyType(normalized)


def _normalize_method_capabilities(
    capabilities: tuple[str | Iterable[str], ...],
    *,
    field: str,
) -> frozenset[str]:
    if not capabilities:
        raise PluginPermissionError(
            f"PermissionPolicy.{field} requires at least one capability name",
            field=field,
            reason="missing_capability",
        )
    if len(capabilities) == 1 and not isinstance(capabilities[0], str):
        value: object = capabilities[0]
    else:
        value = capabilities
    return _normalize_capability_collection(value, field=field)


def _coalesce_alias(
    field: str,
    values: tuple[tuple[str, object | None], ...],
) -> object | None:
    provided = [(name, value) for name, value in values if value is not None]
    if len(provided) > 1:
        names = ", ".join(repr(name) for name, _ in provided)
        raise PluginPermissionError(
            f"Permission policy field {field!r} was provided more than once ({names})",
            field=field,
            reason="duplicate_field",
        )
    return provided[0][1] if provided else None


_POLICY_FIELD_ALIASES: Final[dict[str, tuple[str, ...]]] = {
    "grants": (
        "grants",
        "grant",
        "granted",
        "plugin_grants",
        "granted_capabilities",
    ),
    "denials": (
        "denials",
        "deny",
        "denied",
        "plugin_denials",
        "denied_capabilities",
    ),
    "global_grants": (
        "global_grants",
        "global",
        "global_granted",
        "globally_granted",
        "global_capabilities",
    ),
    "allow_high_risk_globally": ("allow_high_risk_globally",),
    "default_allow": ("default_allow",),
}
_KNOWN_POLICY_FIELDS: Final[frozenset[str]] = frozenset(
    alias for aliases in _POLICY_FIELD_ALIASES.values() for alias in aliases
)


@dataclass(frozen=True, slots=True, init=False)
class PermissionPolicy:
    """Immutable least-privilege policy for plugin capability permissions.

    Capabilities are denied by default. Per-plugin grants authorize only the
    named plugin, while explicit per-plugin denials always take precedence over
    any grant. High-risk capabilities require an explicit per-plugin grant even
    when globally granted unless ``allow_high_risk_globally`` is enabled.
    Unknown capabilities are always denied.
    """

    grants: Mapping[str, frozenset[str]]
    denials: Mapping[str, frozenset[str]]
    global_grants: frozenset[str]
    allow_high_risk_globally: bool = False
    default_allow: bool = False

    def __init__(
        self,
        grants: Mapping[str, Collection[str]] | None = None,
        denials: Mapping[str, Collection[str]] | None = None,
        global_grants: Collection[str] | None = None,
        allow_high_risk_globally: bool = False,
        default_allow: bool = False,
        *,
        granted: Mapping[str, Collection[str]] | None = None,
        denied: Mapping[str, Collection[str]] | None = None,
        plugin_grants: Mapping[str, Collection[str]] | None = None,
        plugin_denials: Mapping[str, Collection[str]] | None = None,
        global_capabilities: Collection[str] | None = None,
        global_granted: Collection[str] | None = None,
        globally_granted: Collection[str] | None = None,
    ) -> None:
        grants_value = _coalesce_alias(
            "grants",
            (
                ("grants", grants),
                ("granted", granted),
                ("plugin_grants", plugin_grants),
            ),
        )
        denials_value = _coalesce_alias(
            "denials",
            (
                ("denials", denials),
                ("denied", denied),
                ("plugin_denials", plugin_denials),
            ),
        )
        global_grants_value = _coalesce_alias(
            "global_grants",
            (
                ("global_grants", global_grants),
                ("global_capabilities", global_capabilities),
                ("global_granted", global_granted),
                ("globally_granted", globally_granted),
            ),
        )
        normalized_grants = _normalize_plugin_capabilities(
            {} if grants_value is None else grants_value,
            field="grants",
        )
        normalized_denials = _normalize_plugin_capabilities(
            {} if denials_value is None else denials_value,
            field="denials",
        )
        normalized_global_grants = _normalize_capability_collection(
            frozenset() if global_grants_value is None else global_grants_value,
            field="global_grants",
        )
        validated_high_risk_globally = _validate_bool(
            allow_high_risk_globally,
            field="allow_high_risk_globally",
        )
        validated_default_allow = _validate_bool(
            default_allow,
            field="default_allow",
        )
        object.__setattr__(self, "grants", normalized_grants)
        object.__setattr__(self, "denials", normalized_denials)
        object.__setattr__(self, "global_grants", normalized_global_grants)
        object.__setattr__(
            self,
            "allow_high_risk_globally",
            validated_high_risk_globally,
        )
        object.__setattr__(self, "default_allow", validated_default_allow)

    def __hash__(self) -> int:
        return hash(
            (
                tuple(
                    (plugin, tuple(sorted(capabilities)))
                    for plugin, capabilities in sorted(self.grants.items())
                ),
                tuple(
                    (plugin, tuple(sorted(capabilities)))
                    for plugin, capabilities in sorted(self.denials.items())
                ),
                tuple(sorted(self.global_grants)),
                self.allow_high_risk_globally,
                self.default_allow,
            )
        )

    @property
    def granted(self) -> Mapping[str, frozenset[str]]:
        """Alias for the per-plugin capability grants mapping."""

        return self.grants

    @property
    def denied(self) -> Mapping[str, frozenset[str]]:
        """Alias for the per-plugin capability denials mapping."""

        return self.denials

    @property
    def global_capabilities(self) -> frozenset[str]:
        """Alias for the globally granted capability set."""

        return self.global_grants

    def granted_for(self, plugin: str) -> frozenset[str]:
        """Return the capabilities explicitly granted to ``plugin``."""

        validated_plugin = _validate_plugin_name(plugin)
        return self.grants.get(validated_plugin, frozenset())

    def denied_for(self, plugin: str) -> frozenset[str]:
        """Return the capabilities explicitly denied to ``plugin``."""

        validated_plugin = _validate_plugin_name(plugin)
        return self.denials.get(validated_plugin, frozenset())

    def decide(self, plugin: str, capability: str) -> PermissionDecision:
        """Evaluate whether ``plugin`` may use ``capability``.

        Evaluation order is: unknown capability, explicit per-plugin deny,
        explicit per-plugin grant, global grant (with high-risk protection),
        and finally the secure default deny.
        """

        validated_plugin = _validate_plugin_name(plugin)
        if not isinstance(capability, str):
            raise PluginPermissionError(
                "Permission decision capability must be a string",
                field="capability",
                reason="invalid_type",
                details={"value_type": type(capability).__name__},
            )
        risk = CAPABILITY_RISKS.get(capability)
        if risk is None:
            return PermissionDecision(
                allowed=False,
                plugin=validated_plugin,
                capability=capability,
                reason=REASON_UNKNOWN_CAPABILITY,
                message=(
                    f"Unknown capability {capability!r} is always denied; known "
                    f"capabilities are: {', '.join(sorted(KNOWN_CAPABILITIES))}"
                ),
            )
        if capability in self.denials.get(validated_plugin, frozenset()):
            return PermissionDecision(
                allowed=False,
                plugin=validated_plugin,
                capability=capability,
                reason=REASON_EXPLICIT_DENY,
                message=(
                    f"Plugin {validated_plugin!r} is explicitly denied capability "
                    f"{capability!r}"
                ),
            )
        if capability in self.grants.get(validated_plugin, frozenset()):
            return PermissionDecision(
                allowed=True,
                plugin=validated_plugin,
                capability=capability,
                reason=REASON_PLUGIN_GRANT,
                message=(
                    f"Plugin {validated_plugin!r} is explicitly granted capability "
                    f"{capability!r}"
                ),
            )
        globally_granted = capability in self.global_grants or self.default_allow
        if globally_granted:
            if risk.requires_explicit_grant and not self.allow_high_risk_globally:
                return PermissionDecision(
                    allowed=False,
                    plugin=validated_plugin,
                    capability=capability,
                    reason=REASON_HIGH_RISK_REQUIRES_EXPLICIT_GRANT,
                    message=(
                        f"High-risk capability {capability!r} requires an explicit "
                        f"per-plugin grant for plugin {validated_plugin!r}; global "
                        "grants do not apply unless allow_high_risk_globally is "
                        "enabled"
                    ),
                )
            if capability in self.global_grants:
                return PermissionDecision(
                    allowed=True,
                    plugin=validated_plugin,
                    capability=capability,
                    reason=REASON_GLOBAL_GRANT,
                    message=(
                        f"Capability {capability!r} is granted globally to plugin "
                        f"{validated_plugin!r}"
                    ),
                )
            return PermissionDecision(
                allowed=True,
                plugin=validated_plugin,
                capability=capability,
                reason=REASON_DEFAULT_ALLOW,
                message=(
                    f"Capability {capability!r} is allowed for plugin "
                    f"{validated_plugin!r} by the policy default"
                ),
            )
        return PermissionDecision(
            allowed=False,
            plugin=validated_plugin,
            capability=capability,
            reason=REASON_DEFAULT_DENY,
            message=(
                f"Capability {capability!r} is not granted to plugin "
                f"{validated_plugin!r} (default deny)"
            ),
        )

    def evaluate(self, plugin: str, capability: str) -> PermissionDecision:
        """Alias for :meth:`decide`."""

        return self.decide(plugin, capability)

    def check(self, plugin: str, capability: str) -> PermissionDecision:
        """Alias for :meth:`decide`."""

        return self.decide(plugin, capability)

    def is_allowed(self, plugin: str, capability: str) -> bool:
        """Return whether ``plugin`` may use ``capability``."""

        return self.decide(plugin, capability).allowed

    def can(self, plugin: str, capability: str) -> bool:
        """Alias for :meth:`is_allowed`."""

        return self.is_allowed(plugin, capability)

    def require(self, plugin: str, capability: str) -> PermissionDecision:
        """Return an allowed decision or raise :class:`PluginPermissionDenied`."""

        decision = self.decide(plugin, capability)
        if not decision.allowed:
            raise PluginPermissionDenied(decision)
        return decision

    def grant(
        self,
        plugin: str,
        *capabilities: str | Iterable[str],
    ) -> PermissionPolicy:
        """Return a new policy with capabilities explicitly granted to ``plugin``."""

        validated_plugin = _validate_plugin_name(plugin)
        added = _normalize_method_capabilities(capabilities, field="grant")
        updated = {
            name: set(values) for name, values in self.grants.items()
        }
        updated.setdefault(validated_plugin, set()).update(added)
        return PermissionPolicy(
            grants={name: frozenset(values) for name, values in updated.items()},
            denials=self.denials,
            global_grants=self.global_grants,
            allow_high_risk_globally=self.allow_high_risk_globally,
            default_allow=self.default_allow,
        )

    def deny(
        self,
        plugin: str,
        *capabilities: str | Iterable[str],
    ) -> PermissionPolicy:
        """Return a new policy with capabilities explicitly denied to ``plugin``."""

        validated_plugin = _validate_plugin_name(plugin)
        added = _normalize_method_capabilities(capabilities, field="deny")
        updated = {
            name: set(values) for name, values in self.denials.items()
        }
        updated.setdefault(validated_plugin, set()).update(added)
        return PermissionPolicy(
            grants=self.grants,
            denials={name: frozenset(values) for name, values in updated.items()},
            global_grants=self.global_grants,
            allow_high_risk_globally=self.allow_high_risk_globally,
            default_allow=self.default_allow,
        )

    def revoke(
        self,
        plugin: str,
        *capabilities: str | Iterable[str],
    ) -> PermissionPolicy:
        """Return a new policy without the specified per-plugin grants or denials."""

        validated_plugin = _validate_plugin_name(plugin)
        removed = _normalize_method_capabilities(capabilities, field="revoke")
        grants = {name: set(values) for name, values in self.grants.items()}
        denials = {name: set(values) for name, values in self.denials.items()}
        if validated_plugin in grants:
            grants[validated_plugin].difference_update(removed)
            if not grants[validated_plugin]:
                del grants[validated_plugin]
        if validated_plugin in denials:
            denials[validated_plugin].difference_update(removed)
            if not denials[validated_plugin]:
                del denials[validated_plugin]
        return PermissionPolicy(
            grants={name: frozenset(values) for name, values in grants.items()},
            denials={name: frozenset(values) for name, values in denials.items()},
            global_grants=self.global_grants,
            allow_high_risk_globally=self.allow_high_risk_globally,
            default_allow=self.default_allow,
        )

    def with_global_grants(
        self,
        *capabilities: str | Iterable[str],
    ) -> PermissionPolicy:
        """Return a new policy with additional globally granted capabilities."""

        added = _normalize_method_capabilities(capabilities, field="with_global_grants")
        return PermissionPolicy(
            grants=self.grants,
            denials=self.denials,
            global_grants=self.global_grants | added,
            allow_high_risk_globally=self.allow_high_risk_globally,
            default_allow=self.default_allow,
        )

    def evaluate_manifest(
        self,
        manifest: PluginManifest,
    ) -> ManifestPermissionEvaluation:
        """Evaluate every capability declared by ``manifest`` under this policy."""

        if not isinstance(manifest, PluginManifest):
            raise PluginManifestError(
                "PermissionPolicy.evaluate_manifest expects a PluginManifest",
                field="manifest",
                reason="invalid_type",
                details={"value_type": type(manifest).__name__},
            )
        decisions: list[PermissionDecision] = []
        granted: set[str] = set()
        missing: set[str] = set()
        denied: set[str] = set()
        unknown: set[str] = set()
        for capability in sorted(manifest.capabilities):
            decision = self.decide(manifest.name, capability)
            decisions.append(decision)
            if decision.allowed:
                granted.add(capability)
            elif decision.reason == REASON_EXPLICIT_DENY:
                denied.add(capability)
            elif decision.reason == REASON_UNKNOWN_CAPABILITY:
                denied.add(capability)
                unknown.add(capability)
            else:
                missing.add(capability)
        is_fully_granted = not missing and not denied and not unknown
        return ManifestPermissionEvaluation(
            plugin=manifest.name,
            decisions=tuple(decisions),
            granted=frozenset(granted),
            missing=frozenset(missing),
            denied=frozenset(denied),
            unknown=frozenset(unknown),
            is_fully_granted=is_fully_granted,
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of this policy."""

        payload: dict[str, Any] = {
            "grants": {
                plugin: sorted(self.grants[plugin]) for plugin in sorted(self.grants)
            },
            "denials": {
                plugin: sorted(self.denials[plugin]) for plugin in sorted(self.denials)
            },
            "global_grants": sorted(self.global_grants),
            "allow_high_risk_globally": self.allow_high_risk_globally,
        }
        if self.default_allow:
            payload["default_allow"] = True
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PermissionPolicy:
        """Build and validate a permission policy from a mapping payload."""

        if not isinstance(data, Mapping):
            raise PluginPermissionError(
                "Permission policy payload must be a mapping",
                field="policy",
                reason="invalid_type",
                details={"value_type": type(data).__name__},
            )
        for key in data:
            if not isinstance(key, str):
                raise PluginPermissionError(
                    "Permission policy payload contains a non-string field name",
                    field="policy",
                    reason="invalid_field_name",
                    details={"field_type": type(key).__name__},
                )
        unknown = sorted(set(data) - _KNOWN_POLICY_FIELDS)
        if unknown:
            raise PluginPermissionError(
                f"Permission policy contains unknown field(s): {', '.join(unknown)}",
                field=unknown[0],
                reason="unknown_field",
                details={"unknown_fields": unknown},
            )
        values: dict[str, object] = {}
        for canonical, aliases in _POLICY_FIELD_ALIASES.items():
            present = [alias for alias in aliases if alias in data]
            if len(present) > 1:
                raise PluginPermissionError(
                    f"Permission policy field {canonical!r} was provided more than "
                    f"once: {', '.join(repr(name) for name in present)}",
                    field=canonical,
                    reason="duplicate_field",
                )
            if present:
                values[canonical] = data[present[0]]
        grants = (
            _normalize_plugin_capabilities(values["grants"], field="grants")
            if "grants" in values
            else {}
        )
        denials = (
            _normalize_plugin_capabilities(values["denials"], field="denials")
            if "denials" in values
            else {}
        )
        global_grants = (
            _normalize_capability_collection(
                values["global_grants"],
                field="global_grants",
            )
            if "global_grants" in values
            else frozenset()
        )
        allow_high_risk_globally = (
            _validate_bool(
                values["allow_high_risk_globally"],
                field="allow_high_risk_globally",
            )
            if "allow_high_risk_globally" in values
            else False
        )
        default_allow = (
            _validate_bool(
                values["default_allow"],
                field="default_allow",
            )
            if "default_allow" in values
            else False
        )
        return cls(
            grants=grants,
            denials=denials,
            global_grants=global_grants,
            allow_high_risk_globally=allow_high_risk_globally,
            default_allow=default_allow,
        )


@dataclass(frozen=True, slots=True)
class ManifestPermissionEvaluation:
    """Batch permission evaluation for all capabilities declared by a manifest."""

    plugin: str
    decisions: tuple[PermissionDecision, ...]
    granted: frozenset[str]
    missing: frozenset[str]
    denied: frozenset[str]
    unknown: frozenset[str]
    is_fully_granted: bool

    @property
    def capabilities(self) -> frozenset[str]:
        """Return every capability evaluated by this report."""

        return frozenset(decision.capability for decision in self.decisions)

    @property
    def not_granted(self) -> frozenset[str]:
        """Return the union of missing, explicitly denied, and unknown capabilities."""

        return self.missing | self.denied | self.unknown

    def decision_for(self, capability: str) -> PermissionDecision | None:
        """Return the decision for ``capability``, if it was evaluated."""

        for decision in self.decisions:
            if decision.capability == capability:
                return decision
        return None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the manifest evaluation."""

        return {
            "plugin": self.plugin,
            "decisions": [decision.to_dict() for decision in self.decisions],
            "granted": sorted(self.granted),
            "missing": sorted(self.missing),
            "denied": sorted(self.denied),
            "unknown": sorted(self.unknown),
            "is_fully_granted": self.is_fully_granted,
        }


ManifestPermissionReport = ManifestPermissionEvaluation


def evaluate_manifest(
    manifest: PluginManifest,
    policy: PermissionPolicy | None = None,
) -> ManifestPermissionEvaluation:
    """Evaluate every capability declared by ``manifest`` under ``policy``.

    When ``policy`` is omitted, a secure default-deny policy is used.
    """

    active_policy = PermissionPolicy() if policy is None else policy
    if not isinstance(active_policy, PermissionPolicy):
        raise PluginPermissionError(
            "evaluate_manifest policy must be a PermissionPolicy",
            field="policy",
            reason="invalid_type",
            details={"value_type": type(active_policy).__name__},
        )
    return active_policy.evaluate_manifest(manifest)


__all__ = [
    "CAPABILITY_RISKS",
    "CAPABILITY_RISK_LEVELS",
    "CapabilityRisk",
    "CapabilityRiskInfo",
    "CapabilityRiskLevel",
    "KNOWN_CAPABILITIES",
    "ManifestPermissionEvaluation",
    "ManifestPermissionReport",
    "PermissionDecision",
    "PermissionPolicy",
    "PluginPermissionDenied",
    "PluginPermissionError",
    "PluginPermissionPolicyError",
    "REASON_DEFAULT_ALLOW",
    "REASON_DEFAULT_DENY",
    "REASON_EXPLICIT_DENY",
    "REASON_GLOBAL_GRANT",
    "REASON_HIGH_RISK_REQUIRES_EXPLICIT_GRANT",
    "REASON_PLUGIN_GRANT",
    "REASON_UNKNOWN_CAPABILITY",
    "RiskLevel",
    "evaluate_manifest",
]

"""Audit entries and JSON state serialization for PrivacyService."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any

from ._common import (
    ensure_utc,
    format_utc,
    parse_utc,
    require_int,
    require_text,
    thaw_json,
)
from .consent import ConsentManager
from .errors import PrivacyError, PrivacySerializationError, PrivacyValidationError
from .pii import RedactionStrategy, coerce_redaction_strategy
from .retention import RetentionPolicy
from .subjects import ErasureCertificate

PRIVACY_STATE_FORMAT = "flowforge.privacy.state"
PRIVACY_STATE_VERSION = 1


@dataclass(frozen=True, slots=True)
class PrivacyAuditEntry:
    """In-memory audit record for one privacy service operation."""

    operation: str
    subject: str | None
    actor: str | None
    at: datetime
    outcome: str
    details: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        require_text(self.operation, field_name="operation")
        require_text(self.outcome, field_name="outcome")
        if self.subject is not None and not isinstance(self.subject, str):
            raise PrivacyValidationError(
                "PrivacyAuditEntry.subject must be a string or None",
                details={"field": "subject", "value_type": type(self.subject).__name__},
            )
        if self.actor is not None and not isinstance(self.actor, str):
            raise PrivacyValidationError(
                "PrivacyAuditEntry.actor must be a string or None",
                details={"field": "actor", "value_type": type(self.actor).__name__},
            )
        if not isinstance(self.details, Mapping):
            raise PrivacyValidationError(
                "PrivacyAuditEntry.details must be a mapping",
                details={"field": "details", "value_type": type(self.details).__name__},
            )
        object.__setattr__(self, "at", ensure_utc(self.at, field_name="at"))
        object.__setattr__(self, "details", MappingProxyType(dict(self.details)))

    def to_dict(self) -> dict[str, Any]:
        """Serialize the audit entry to JSON-compatible primitives."""

        return {
            "operation": self.operation,
            "subject": self.subject,
            "actor": self.actor,
            "at": format_utc(self.at, field_name="at"),
            "outcome": self.outcome,
            "details": thaw_json(self.details),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PrivacyAuditEntry:
        """Deserialize an audit entry from state data."""

        if not isinstance(data, Mapping):
            raise PrivacySerializationError(
                "Privacy audit entry must be a mapping",
                field="audit",
                value=type(data).__name__,
            )
        details = data.get("details", {})
        if not isinstance(details, Mapping):
            raise PrivacySerializationError(
                "Privacy audit entry details must be a mapping",
                field="audit",
            )
        try:
            return cls(
                operation=data["operation"],
                subject=data.get("subject"),
                actor=data.get("actor"),
                at=parse_utc(data["at"], field_name="at"),
                outcome=data["outcome"],
                details=dict(details),
            )
        except KeyError as exc:
            raise PrivacySerializationError(
                f"Privacy audit entry is missing field {exc.args[0]!r}",
                field="audit",
            ) from exc
        except PrivacyValidationError as exc:
            if isinstance(exc, PrivacySerializationError):
                raise
            raise PrivacySerializationError(
                "Invalid privacy audit entry in state",
                field="audit",
                details={"reason": str(exc)},
            ) from exc


@dataclass(frozen=True, slots=True)
class ParsedPrivacyState:
    """Validated, not-yet-applied privacy service state."""

    redaction_strategy: RedactionStrategy
    max_redaction_depth: int
    retention_policies: tuple[RetentionPolicy, ...]
    consents: Mapping[str, Any]
    certificates: tuple[ErasureCertificate, ...]
    audit_entries: tuple[PrivacyAuditEntry, ...]


def serialize_privacy_state(
    *,
    redaction_strategy: RedactionStrategy,
    max_redaction_depth: int,
    retention_policies: Iterable[RetentionPolicy],
    consent_manager: ConsentManager,
    certificates: Iterable[ErasureCertificate],
    audit_entries: Iterable[PrivacyAuditEntry],
) -> dict[str, Any]:
    """Build the JSON-compatible non-source privacy state payload."""

    return {
        "format": PRIVACY_STATE_FORMAT,
        "version": PRIVACY_STATE_VERSION,
        "redaction_strategy": redaction_strategy.value,
        "max_redaction_depth": max_redaction_depth,
        "retention_policies": [policy.to_dict() for policy in retention_policies],
        "consents": consent_manager.export_state(),
        "certificates": [certificate.to_dict() for certificate in certificates],
        "audit": [entry.to_dict() for entry in audit_entries],
    }


def parse_privacy_state(state: Mapping[str, Any] | str) -> ParsedPrivacyState:
    """Validate and parse privacy state without mutating any service."""

    if isinstance(state, str):
        try:
            payload: Any = json.loads(state)
        except json.JSONDecodeError as exc:
            raise PrivacySerializationError(
                "Privacy state is not valid JSON",
                field="state",
            ) from exc
    else:
        payload = state
    if not isinstance(payload, Mapping):
        raise PrivacySerializationError(
            "Privacy state must be a mapping",
            field="state",
            value=type(payload).__name__,
        )
    state_format = payload.get("format", PRIVACY_STATE_FORMAT)
    if state_format != PRIVACY_STATE_FORMAT:
        raise PrivacySerializationError(
            "Unsupported privacy state format",
            field="format",
            value=state_format,
        )
    version = payload.get("version", PRIVACY_STATE_VERSION)
    if isinstance(version, bool) or not isinstance(version, int) or version != PRIVACY_STATE_VERSION:
        raise PrivacySerializationError(
            "Unsupported privacy state version",
            field="version",
            value=version,
        )
    try:
        strategy = coerce_redaction_strategy(
            payload.get("redaction_strategy", RedactionStrategy.MASK.value)
        )
        depth = require_int(
            payload.get("max_redaction_depth", 32),
            field_name="max_redaction_depth",
            minimum=0,
        )
        raw_policies = payload.get("retention_policies", [])
        if not isinstance(raw_policies, list):
            raise PrivacySerializationError(
                "retention_policies must be a list",
                field="retention_policies",
            )
        policies: list[RetentionPolicy] = []
        categories: set[str] = set()
        for raw_policy in raw_policies:
            policy = RetentionPolicy.from_dict(raw_policy)
            if policy.category in categories:
                raise PrivacySerializationError(
                    f"Duplicate retention policy for category {policy.category!r}",
                    field="retention_policies",
                    value=policy.category,
                )
            categories.add(policy.category)
            policies.append(policy)
        consents = payload.get("consents", {"purposes": [], "history": []})
        if not isinstance(consents, Mapping):
            raise PrivacySerializationError(
                "consents must be a mapping",
                field="consents",
            )
        temporary_consent = ConsentManager()
        temporary_consent.import_state(consents)
        raw_certificates = payload.get("certificates", [])
        if not isinstance(raw_certificates, list):
            raise PrivacySerializationError(
                "certificates must be a list",
                field="certificates",
            )
        certificates: list[ErasureCertificate] = []
        certificate_ids: set[str] = set()
        for raw_certificate in raw_certificates:
            certificate = ErasureCertificate.from_dict(raw_certificate)
            if certificate.id in certificate_ids:
                raise PrivacySerializationError(
                    f"Duplicate erasure certificate id {certificate.id!r}",
                    field="certificates",
                    value=certificate.id,
                )
            certificate_ids.add(certificate.id)
            certificates.append(certificate)
        raw_audit = payload.get("audit", [])
        if not isinstance(raw_audit, list):
            raise PrivacySerializationError(
                "audit must be a list",
                field="audit",
            )
        audit_entries = [PrivacyAuditEntry.from_dict(item) for item in raw_audit]
    except PrivacySerializationError:
        raise
    except PrivacyError as exc:
        raise PrivacySerializationError(
            "Invalid privacy state",
            field="state",
            details={"reason": str(exc)},
        ) from exc
    return ParsedPrivacyState(
        redaction_strategy=strategy,
        max_redaction_depth=depth,
        retention_policies=tuple(policies),
        consents=dict(consents),
        certificates=tuple(certificates),
        audit_entries=tuple(audit_entries),
    )

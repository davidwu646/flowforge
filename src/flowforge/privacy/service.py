"""PrivacyService facade combining scanning, retention, subjects, and consent."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from ._common import canonical_json, ensure_utc, require_int, require_text, utc_now
from ._state import (
    PRIVACY_STATE_FORMAT,
    PRIVACY_STATE_VERSION,
    PrivacyAuditEntry,
    parse_privacy_state,
    serialize_privacy_state,
)
from .consent import ConsentEvent, ConsentManager, ConsentReceipt, Purpose
from .errors import ErasureBlockedError, PrivacyError, PrivacyValidationError
from .pii import (
    Finding,
    RedactionStrategy,
    coerce_redaction_strategy,
    redact_mapping as redact_pii_mapping,
    redact_text as redact_pii_text,
    scan_text as scan_pii_text,
)
from .retention import RetentionDecision, RetentionEngine, RetentionPolicy, RetentionRecord
from .subjects import (
    DataSource,
    ErasureCertificate,
    ErasureMode,
    ErasurePlan,
    SubjectDataRegistry,
    SubjectExportBundle,
)

PrivacyClock = Callable[[], datetime]


class PrivacyService:
    """High-level privacy toolkit facade with an in-memory audit trail."""

    def __init__(
        self,
        *,
        retention_engine: RetentionEngine | None = None,
        subject_registry: SubjectDataRegistry | None = None,
        consent_manager: ConsentManager | None = None,
        redaction_strategy: RedactionStrategy | str = RedactionStrategy.MASK,
        max_redaction_depth: int = 32,
        clock: PrivacyClock | None = None,
    ) -> None:
        if clock is not None and not callable(clock):
            raise PrivacyValidationError(
                "clock must be callable",
                details={"field": "clock", "value_type": type(clock).__name__},
            )
        if retention_engine is not None and not isinstance(retention_engine, RetentionEngine):
            raise PrivacyValidationError(
                "retention_engine must be a RetentionEngine",
                details={"field": "retention_engine", "value_type": type(retention_engine).__name__},
            )
        if subject_registry is not None and not isinstance(subject_registry, SubjectDataRegistry):
            raise PrivacyValidationError(
                "subject_registry must be a SubjectDataRegistry",
                details={"field": "subject_registry", "value_type": type(subject_registry).__name__},
            )
        if consent_manager is not None and not isinstance(consent_manager, ConsentManager):
            raise PrivacyValidationError(
                "consent_manager must be a ConsentManager",
                details={"field": "consent_manager", "value_type": type(consent_manager).__name__},
            )
        self._clock: PrivacyClock = clock or utc_now
        self._retention = retention_engine or RetentionEngine(clock=self._clock)
        self._subjects = subject_registry or SubjectDataRegistry(clock=self._clock)
        self._consent = consent_manager or ConsentManager(clock=self._clock)
        self._redaction_strategy = coerce_redaction_strategy(redaction_strategy)
        self._max_redaction_depth = require_int(
            max_redaction_depth, field_name="max_redaction_depth", minimum=0
        )
        self._audit: list[PrivacyAuditEntry] = []

    @property
    def retention(self) -> RetentionEngine:
        """The configured retention engine."""
        return self._retention

    @property
    def subjects(self) -> SubjectDataRegistry:
        """The configured subject data registry."""
        return self._subjects

    @property
    def consent(self) -> ConsentManager:
        """The configured consent manager."""
        return self._consent

    @property
    def redaction_strategy(self) -> RedactionStrategy:
        """The default redaction strategy for this service."""
        return self._redaction_strategy

    @property
    def max_redaction_depth(self) -> int:
        """The default mapping redaction depth limit."""
        return self._max_redaction_depth

    @property
    def audit_trail(self) -> tuple[PrivacyAuditEntry, ...]:
        """Return recorded privacy operations in insertion order."""
        return tuple(self._audit)

    @property
    def audit_entries(self) -> tuple[PrivacyAuditEntry, ...]:
        """Alias for :attr:`audit_trail`."""
        return self.audit_trail

    def _now(self) -> datetime:
        return ensure_utc(self._clock(), field_name="clock")

    def _record_audit(
        self,
        operation: str,
        *,
        subject: object | None = None,
        actor: object | None = None,
        outcome: str = "success",
        details: Mapping[str, Any] | None = None,
    ) -> PrivacyAuditEntry:
        subject_text = None if subject is None else (subject if isinstance(subject, str) else repr(subject))
        actor_text = "system" if actor is None else (actor if isinstance(actor, str) else repr(actor))
        entry = PrivacyAuditEntry(
            operation=operation,
            subject=subject_text,
            actor=actor_text,
            at=self._now(),
            outcome=outcome,
            details=details or {},
        )
        self._audit.append(entry)
        return entry

    def scan_text(self, text: str, *, actor: str | None = None) -> tuple[Finding, ...]:
        """Scan text for PII and audit the operation."""
        try:
            findings = scan_pii_text(text)
        except PrivacyError as exc:
            self._record_audit("scan_text", actor=actor, outcome="failed", details={"error_code": exc.code})
            raise
        self._record_audit(
            "scan_text",
            actor=actor,
            details={
                "findings": len(findings),
                "categories": [finding.category.value for finding in findings],
            },
        )
        return findings

    def redact_text(
        self,
        text: str,
        *,
        strategy: RedactionStrategy | str | None = None,
        findings: Iterable[Finding] | None = None,
        actor: str | None = None,
    ) -> str:
        """Redact PII in text using the service default or an explicit strategy."""
        try:
            normalized = self._redaction_strategy if strategy is None else coerce_redaction_strategy(strategy)
            result = redact_pii_text(text, normalized, findings=findings)
        except PrivacyError as exc:
            self._record_audit("redact_text", actor=actor, outcome="failed", details={"error_code": exc.code})
            raise
        self._record_audit("redact_text", actor=actor, details={"strategy": normalized.value})
        return result

    def redact_mapping(
        self,
        value: Any,
        *,
        strategy: RedactionStrategy | str | None = None,
        max_depth: int | None = None,
        sensitive_keys: Sequence[str] | None = None,
        actor: str | None = None,
    ) -> Any:
        """Recursively redact nested data using the service configuration."""
        try:
            normalized = self._redaction_strategy if strategy is None else coerce_redaction_strategy(strategy)
            depth = (
                self._max_redaction_depth
                if max_depth is None
                else require_int(max_depth, field_name="max_depth", minimum=0)
            )
            result = redact_pii_mapping(value, normalized, max_depth=depth, sensitive_keys=sensitive_keys)
        except PrivacyError as exc:
            self._record_audit("redact_mapping", actor=actor, outcome="failed", details={"error_code": exc.code})
            raise
        self._record_audit(
            "redact_mapping", actor=actor, details={"strategy": normalized.value, "max_depth": depth}
        )
        return result

    def set_redaction_strategy(
        self,
        strategy: RedactionStrategy | str,
        *,
        actor: str | None = None,
    ) -> RedactionStrategy:
        """Update the default redaction strategy."""
        try:
            normalized = coerce_redaction_strategy(strategy)
        except PrivacyError as exc:
            self._record_audit(
                "set_redaction_strategy", actor=actor, outcome="failed", details={"error_code": exc.code}
            )
            raise
        previous = self._redaction_strategy
        self._redaction_strategy = normalized
        self._record_audit(
            "set_redaction_strategy",
            actor=actor,
            details={"previous": previous.value, "strategy": normalized.value},
        )
        return normalized

    def add_retention_policy(
        self,
        policy: RetentionPolicy,
        *,
        actor: str | None = None,
    ) -> RetentionPolicy:
        """Add a retention policy and propagate its legal hold to matching sources."""
        try:
            added = self._retention.add_policy(policy)
            if added.legal_hold:
                for source in self._subjects.sources:
                    if source.category == added.category and not source.legal_hold:
                        self._subjects.set_legal_hold(source.name, True)
        except PrivacyError as exc:
            self._record_audit(
                "add_retention_policy", actor=actor, outcome="failed", details={"error_code": exc.code}
            )
            raise
        self._record_audit(
            "add_retention_policy",
            actor=actor,
            details={
                "category": added.category,
                "action": added.action.value,
                "legal_hold": added.legal_hold,
            },
        )
        return added

    def register_source(
        self,
        name: str,
        category: str,
        exporter: Callable[[str], Any],
        eraser: Callable[[str], Any],
        anonymizer: Callable[[str], Any] | None = None,
        *,
        legal_hold: bool = False,
        actor: str | None = None,
    ) -> DataSource:
        """Register a subject data source through the facade."""
        try:
            source = self._subjects.register_source(
                name, category, exporter, eraser, anonymizer, legal_hold=legal_hold
            )
            if not source.legal_hold and category in self._retention.categories:
                if self._retention.get_policy(category).legal_hold:
                    source = self._subjects.set_legal_hold(source.name, True)
        except PrivacyError as exc:
            self._record_audit(
                "register_source",
                actor=actor,
                outcome="failed",
                details={"source": name, "error_code": exc.code},
            )
            raise
        self._record_audit(
            "register_source",
            actor=actor,
            details={
                "source": source.name,
                "category": source.category,
                "legal_hold": source.legal_hold,
            },
        )
        return source

    def set_legal_hold(
        self,
        source_name: str,
        hold: bool = True,
        *,
        actor: str | None = None,
    ) -> DataSource:
        """Set or clear a source-level legal hold."""
        try:
            source = self._subjects.set_legal_hold(source_name, hold)
        except PrivacyError as exc:
            self._record_audit(
                "set_legal_hold",
                actor=actor,
                outcome="failed",
                details={"source": source_name, "error_code": exc.code},
            )
            raise
        self._record_audit(
            "set_legal_hold", actor=actor, details={"source": source.name, "legal_hold": source.legal_hold}
        )
        return source

    def evaluate_retention(
        self,
        records: Iterable[RetentionRecord | Sequence[Any]],
        *,
        now: datetime | None = None,
        actor: str | None = None,
    ) -> list[RetentionDecision]:
        """Evaluate retention records and audit the decision summary."""
        try:
            decisions = self._retention.evaluate(records, now=now)
        except PrivacyError as exc:
            self._record_audit(
                "retention_evaluate", actor=actor, outcome="failed", details={"error_code": exc.code}
            )
            raise
        self._record_audit(
            "retention_evaluate",
            actor=actor,
            details={
                "decisions": len(decisions),
                "due": sum(1 for decision in decisions if decision.due),
            },
        )
        return decisions

    def export_subject(
        self,
        subject_id: str,
        *,
        dry_run: bool = False,
        actor: str | None = None,
    ) -> SubjectExportBundle:
        """Export a subject's data and audit the result."""
        try:
            bundle = self._subjects.export_subject(subject_id, dry_run=dry_run)
        except PrivacyError as exc:
            self._record_audit(
                "export_subject",
                subject=subject_id,
                actor=actor,
                outcome="failed",
                details={"dry_run": dry_run, "error_code": exc.code},
            )
            raise
        self._record_audit(
            "export_subject",
            subject=subject_id,
            actor=actor,
            details={
                "dry_run": dry_run,
                "sources": len(bundle.sources),
                "records": bundle.total_records,
            },
        )
        return bundle

    def erase_subject(
        self,
        subject_id: str,
        mode: ErasureMode | str = ErasureMode.DELETE,
        *,
        dry_run: bool = False,
        raise_on_blocked: bool = False,
        actor: str | None = None,
    ) -> ErasureCertificate | ErasurePlan:
        """Erase or anonymize a subject's data and audit the outcome."""
        try:
            result = self._subjects.erase_subject(
                subject_id, mode, dry_run=dry_run, raise_on_blocked=raise_on_blocked
            )
        except ErasureBlockedError as exc:
            self._record_audit(
                "erase_subject",
                subject=subject_id,
                actor=actor,
                outcome="blocked",
                details={
                    "dry_run": dry_run,
                    "error_code": exc.code,
                    "certificate_id": exc.certificate_id,
                },
            )
            raise
        except PrivacyError as exc:
            self._record_audit(
                "erase_subject",
                subject=subject_id,
                actor=actor,
                outcome="failed",
                details={"dry_run": dry_run, "error_code": exc.code},
            )
            raise
        if isinstance(result, ErasurePlan):
            outcome = "planned"
            details: dict[str, Any] = {
                "mode": result.mode.value,
                "dry_run": True,
                "blocked": len(result.blocked_sources),
            }
        else:
            if result.has_failures:
                outcome = "partial_failure"
            elif result.has_skips:
                outcome = "skipped_legal_hold"
            else:
                outcome = "success"
            details = {
                "mode": result.mode.value,
                "dry_run": False,
                "failed": len(result.failed_sources),
                "skipped": len(result.skipped_sources),
                "certificate_id": result.id,
            }
        self._record_audit(
            "erase_subject", subject=subject_id, actor=actor, outcome=outcome, details=details
        )
        return result

    def register_purpose(self, purpose: Purpose, *, actor: str | None = None) -> Purpose:
        """Register a consent purpose through the facade."""
        try:
            registered = self._consent.register_purpose(purpose)
        except PrivacyError as exc:
            self._record_audit(
                "register_purpose", actor=actor, outcome="failed", details={"error_code": exc.code}
            )
            raise
        self._record_audit(
            "register_purpose",
            actor=actor,
            details={"purpose_id": registered.id, "required": registered.required},
        )
        return registered

    def grant_consent(
        self,
        subject_id: str,
        purpose_id: str,
        *,
        source: str = "api",
        at: datetime | None = None,
        actor: str | None = None,
    ) -> ConsentEvent:
        """Grant consent and audit the operation."""
        try:
            event = self._consent.grant(subject_id, purpose_id, source=source, at=at)
        except PrivacyError as exc:
            self._record_audit(
                "grant_consent",
                subject=subject_id,
                actor=actor,
                outcome="failed",
                details={"purpose_id": purpose_id, "source": source, "error_code": exc.code},
            )
            raise
        self._record_audit(
            "grant_consent",
            subject=subject_id,
            actor=actor,
            details={"purpose_id": purpose_id, "source": source},
        )
        return event

    def withdraw_consent(
        self,
        subject_id: str,
        purpose_id: str,
        *,
        source: str = "api",
        at: datetime | None = None,
        actor: str | None = None,
    ) -> ConsentEvent:
        """Withdraw consent and audit the operation."""
        try:
            event = self._consent.withdraw(subject_id, purpose_id, source=source, at=at)
        except PrivacyError as exc:
            self._record_audit(
                "withdraw_consent",
                subject=subject_id,
                actor=actor,
                outcome="failed",
                details={"purpose_id": purpose_id, "source": source, "error_code": exc.code},
            )
            raise
        self._record_audit(
            "withdraw_consent",
            subject=subject_id,
            actor=actor,
            details={"purpose_id": purpose_id, "source": source},
        )
        return event

    def has_consent(
        self,
        subject_id: str,
        purpose_id: str | None = None,
        *,
        include_optional: bool = False,
        actor: str | None = None,
    ) -> bool:
        """Check consent and audit the result."""
        try:
            granted = self._consent.has_consent(subject_id, purpose_id, include_optional=include_optional)
        except PrivacyError as exc:
            self._record_audit(
                "has_consent",
                subject=subject_id,
                actor=actor,
                outcome="failed",
                details={"purpose_id": purpose_id, "error_code": exc.code},
            )
            raise
        self._record_audit(
            "has_consent",
            subject=subject_id,
            actor=actor,
            details={
                "purpose_id": purpose_id,
                "include_optional": include_optional,
                "granted": granted,
            },
        )
        return granted

    def consent_receipt(self, subject_id: str, *, actor: str | None = None) -> ConsentReceipt:
        """Export a consent receipt and audit the operation."""
        try:
            receipt = self._consent.export_receipt(subject_id)
        except PrivacyError as exc:
            self._record_audit(
                "consent_receipt", actor=actor, outcome="failed", details={"error_code": exc.code}
            )
            raise
        self._record_audit(
            "consent_receipt",
            subject=subject_id,
            actor=actor,
            details={"purposes": len(receipt.states), "history": len(receipt.history)},
        )
        return receipt

    def query_audit(
        self,
        *,
        subject: str | None = None,
        operation: str | None = None,
    ) -> tuple[PrivacyAuditEntry, ...]:
        """Return audit entries matching optional subject and operation filters."""
        if subject is not None:
            require_text(subject, field_name="subject")
        if operation is not None:
            require_text(operation, field_name="operation")
        return tuple(
            entry
            for entry in self._audit
            if (subject is None or entry.subject == subject)
            and (operation is None or entry.operation == operation)
        )

    def export_state(self) -> dict[str, Any]:
        """Export non-source privacy configuration and records as JSON data."""
        return serialize_privacy_state(
            redaction_strategy=self._redaction_strategy,
            max_redaction_depth=self._max_redaction_depth,
            retention_policies=self._retention.policies,
            consent_manager=self._consent,
            certificates=self._subjects.certificates,
            audit_entries=self._audit,
        )

    def export_state_json(self) -> str:
        """Export non-source privacy state as deterministic JSON."""
        return canonical_json(self.export_state())

    def import_state(self, state: Mapping[str, Any] | str) -> None:
        """Atomically import policies, consents, certificates, and audit records."""
        parsed = parse_privacy_state(state)
        self._retention.replace_policies(parsed.retention_policies)
        self._consent.import_state(parsed.consents)
        self._subjects.restore_certificates(parsed.certificates)
        self._audit = list(parsed.audit_entries)
        self._redaction_strategy = parsed.redaction_strategy
        self._max_redaction_depth = parsed.max_redaction_depth

    def import_state_json(self, state_json: str) -> None:
        """Import privacy state from a JSON string."""
        self.import_state(state_json)


__all__ = [
    "PRIVACY_STATE_FORMAT",
    "PRIVACY_STATE_VERSION",
    "PrivacyAuditEntry",
    "PrivacyClock",
    "PrivacyService",
]

"""Subject data registry for export bundles, erasure, and certificates."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any

from ._common import (
    canonical_json,
    coerce_enum,
    ensure_utc,
    require_bool,
    require_text,
    utc_now,
)
from ._subject_models import (
    DataSource,
    ErasureCertificate,
    ErasureMode,
    ErasurePlan,
    ErasurePlanAction,
    ErasurePlanEntry,
    ErasureStatus,
    ExportManifestEntry,
    SourceErasureOutcome,
    SourceExport,
    SubjectClock,
    SubjectExportBundle,
)
from .errors import (
    CertificateNotFoundError,
    DuplicateSourceError,
    ErasureBlockedError,
    PrivacyExportError,
    PrivacySerializationError,
    PrivacyValidationError,
    UnknownCategoryError,
    UnknownSourceError,
    UnknownSubjectError,
)


class SubjectDataRegistry:
    """In-memory registry of subject data sources, exports, and erasures."""

    def __init__(
        self,
        *,
        clock: SubjectClock | None = None,
        allowed_categories: Iterable[str] | None = None,
    ) -> None:
        if clock is not None and not callable(clock):
            raise PrivacyValidationError(
                "clock must be callable",
                details={"field": "clock", "value_type": type(clock).__name__},
            )
        self._clock: SubjectClock = clock or utc_now
        if allowed_categories is None:
            self._allowed_categories: frozenset[str] | None = None
        else:
            self._allowed_categories = frozenset(
                require_text(category, field_name="allowed_categories")
                for category in allowed_categories
            )
        self._sources: dict[str, DataSource] = {}
        self._certificates: list[ErasureCertificate] = []
        self._certificates_by_id: dict[str, ErasureCertificate] = {}

    @property
    def sources(self) -> tuple[DataSource, ...]:
        """Return registered sources in registration order."""

        return tuple(self._sources.values())

    @property
    def source_names(self) -> tuple[str, ...]:
        """Return registered source names in registration order."""

        return tuple(self._sources)

    @property
    def certificates(self) -> tuple[ErasureCertificate, ...]:
        """Return stored erasure certificates in creation order."""

        return tuple(self._certificates)

    def register_source(
        self,
        name: str,
        category: str,
        exporter: Callable[[str], Any],
        eraser: Callable[[str], Any],
        anonymizer: Callable[[str], Any] | None = None,
        *,
        legal_hold: bool = False,
    ) -> DataSource:
        """Register a subject data source under a unique name."""

        require_text(name, field_name="name")
        require_text(category, field_name="category")
        if name in self._sources:
            raise DuplicateSourceError(name)
        if self._allowed_categories is not None and category not in self._allowed_categories:
            raise UnknownCategoryError(
                category,
                operation="register_source",
                known=tuple(sorted(self._allowed_categories)),
            )
        source = DataSource(
            name=name,
            category=category,
            exporter=exporter,
            eraser=eraser,
            anonymizer=anonymizer,
            legal_hold=legal_hold,
        )
        self._sources[name] = source
        return source

    def get_source(self, name: str) -> DataSource:
        """Return a registered source or raise :class:`UnknownSourceError`."""

        require_text(name, field_name="name")
        source = self._sources.get(name)
        if source is None:
            raise UnknownSourceError(name, operation="get_source")
        return source

    def set_legal_hold(self, name: str, hold: bool = True) -> DataSource:
        """Update the legal-hold flag for a registered source."""

        require_bool(hold, field_name="hold")
        source = self.get_source(name)
        updated = replace(source, legal_hold=hold)
        self._sources[name] = updated
        return updated

    def _now(self) -> datetime:
        return ensure_utc(self._clock(), field_name="clock")

    @staticmethod
    def _record_count(value: Any) -> int:
        if value is None:
            return 0
        if isinstance(value, (list, tuple, set, frozenset)):
            return len(value)
        return 1

    def export_subject(
        self,
        subject_id: str,
        *,
        dry_run: bool = False,
    ) -> SubjectExportBundle:
        """Export all source data for *subject_id* with a manifest of digests."""

        require_text(subject_id, field_name="subject_id")
        require_bool(dry_run, field_name="dry_run")
        exported_at = self._now()
        if not self._sources:
            raise UnknownSubjectError(subject_id, operation="export")
        source_exports: list[SourceExport] = []
        manifest: list[ExportManifestEntry] = []
        for source in self._sources.values():
            try:
                raw = source.exporter(subject_id)
            except Exception as exc:
                raise PrivacyExportError(
                    f"Failed to export subject {subject_id!r} from source {source.name!r}",
                    subject_id=subject_id,
                    source=source.name,
                    reason="exporter_failed",
                    error_type=type(exc).__name__,
                    details={"error": str(exc)},
                ) from exc
            try:
                canonical = canonical_json(raw)
            except PrivacySerializationError as exc:
                raise PrivacyExportError(
                    f"Exported data for source {source.name!r} is not JSON-serializable",
                    subject_id=subject_id,
                    source=source.name,
                    reason="not_json_serializable",
                    error_type=type(exc).__name__,
                ) from exc
            digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            record_count = self._record_count(raw)
            source_exports.append(
                SourceExport(
                    source=source.name,
                    category=source.category,
                    record_count=record_count,
                    sha256=digest,
                    exported_at=exported_at,
                    data=None if dry_run else raw,
                    dry_run=dry_run,
                )
            )
            manifest.append(
                ExportManifestEntry(
                    source=source.name,
                    category=source.category,
                    record_count=record_count,
                    exported_at=exported_at,
                    sha256=digest,
                )
            )
        if sum(entry.record_count for entry in manifest) == 0:
            raise UnknownSubjectError(
                subject_id,
                operation="export",
                details={"sources": list(self._sources)},
            )
        return SubjectExportBundle(
            subject_id=subject_id,
            exported_at=exported_at,
            dry_run=dry_run,
            sources=tuple(source_exports),
            manifest=tuple(manifest),
        )

    def _build_erasure_plan(self, subject_id: str, mode: ErasureMode) -> ErasurePlan:
        entries: list[ErasurePlanEntry] = []
        for source in self._sources.values():
            if source.legal_hold:
                entries.append(
                    ErasurePlanEntry(
                        source=source.name,
                        category=source.category,
                        action=ErasurePlanAction.SKIP_LEGAL_HOLD,
                        legal_hold=True,
                        callable_name=None,
                    )
                )
            elif mode is ErasureMode.DELETE:
                entries.append(
                    ErasurePlanEntry(
                        source=source.name,
                        category=source.category,
                        action=ErasurePlanAction.DELETE,
                        legal_hold=False,
                        callable_name="eraser",
                    )
                )
            else:
                entries.append(
                    ErasurePlanEntry(
                        source=source.name,
                        category=source.category,
                        action=ErasurePlanAction.ANONYMIZE,
                        legal_hold=False,
                        callable_name=(
                            "anonymizer" if source.anonymizer is not None else "fallback_eraser"
                        ),
                    )
                )
        return ErasurePlan(
            subject_id=subject_id,
            mode=mode,
            generated_at=self._now(),
            entries=tuple(entries),
        )

    def erase_subject(
        self,
        subject_id: str,
        mode: ErasureMode | str = ErasureMode.DELETE,
        *,
        dry_run: bool = False,
        raise_on_blocked: bool = False,
    ) -> ErasureCertificate | ErasurePlan:
        """Erase or anonymize subject data across all sources.

        Legal-hold sources are skipped and reported. Source failures are
        collected while remaining sources continue. Dry runs return a plan
        without invoking any callable.
        """

        require_text(subject_id, field_name="subject_id")
        require_bool(dry_run, field_name="dry_run")
        require_bool(raise_on_blocked, field_name="raise_on_blocked")
        normalized_mode = coerce_enum(ErasureMode, mode, field_name="mode")
        if dry_run:
            return self._build_erasure_plan(subject_id, normalized_mode)
        outcomes: list[SourceErasureOutcome] = []
        for source in self._sources.values():
            if source.legal_hold:
                outcomes.append(
                    SourceErasureOutcome(
                        source=source.name,
                        category=source.category,
                        status=ErasureStatus.SKIPPED_LEGAL_HOLD,
                        mode=normalized_mode,
                        legal_hold=True,
                        detail="legal_hold",
                    )
                )
                continue
            if normalized_mode is ErasureMode.DELETE:
                callable_fn = source.eraser
                method = "eraser"
                success_status = ErasureStatus.ERASED
            elif source.anonymizer is not None:
                callable_fn = source.anonymizer
                method = "anonymizer"
                success_status = ErasureStatus.ANONYMIZED
            else:
                callable_fn = source.eraser
                method = "fallback_eraser"
                success_status = ErasureStatus.ANONYMIZED
            try:
                callable_fn(subject_id)
            except Exception as exc:
                outcomes.append(
                    SourceErasureOutcome(
                        source=source.name,
                        category=source.category,
                        status=ErasureStatus.FAILED,
                        mode=normalized_mode,
                        legal_hold=False,
                        method=method,
                        detail="erasure_failed",
                        error=str(exc),
                        error_type=type(exc).__name__,
                    )
                )
            else:
                outcomes.append(
                    SourceErasureOutcome(
                        source=source.name,
                        category=source.category,
                        status=success_status,
                        mode=normalized_mode,
                        legal_hold=False,
                        method=method,
                    )
                )
        certificate = ErasureCertificate(
            id=uuid.uuid4().hex,
            subject_id=subject_id,
            mode=normalized_mode,
            outcomes=tuple(outcomes),
            completed_at=self._now(),
        )
        self._certificates.append(certificate)
        self._certificates_by_id[certificate.id] = certificate
        if (
            raise_on_blocked
            and outcomes
            and all(outcome.status is ErasureStatus.SKIPPED_LEGAL_HOLD for outcome in outcomes)
        ):
            raise ErasureBlockedError(
                subject_id,
                sources=[outcome.source for outcome in outcomes],
                certificate_id=certificate.id,
            )
        return certificate

    def get_certificate(self, certificate_id: str) -> ErasureCertificate:
        """Return a stored erasure certificate by ID."""

        require_text(certificate_id, field_name="certificate_id")
        certificate = self._certificates_by_id.get(certificate_id)
        if certificate is None:
            raise CertificateNotFoundError(certificate_id)
        return certificate

    def list_certificates(self, subject_id: str | None = None) -> tuple[ErasureCertificate, ...]:
        """List certificates, optionally filtered by subject."""

        if subject_id is None:
            return tuple(self._certificates)
        require_text(subject_id, field_name="subject_id")
        return tuple(
            certificate
            for certificate in self._certificates
            if certificate.subject_id == subject_id
        )

    def restore_certificates(self, certificates: Iterable[ErasureCertificate]) -> None:
        """Atomically replace the in-memory certificate store."""

        collected: list[ErasureCertificate] = []
        by_id: dict[str, ErasureCertificate] = {}
        for certificate in certificates:
            if not isinstance(certificate, ErasureCertificate):
                raise PrivacyValidationError(
                    "certificates must contain only ErasureCertificate instances",
                    details={"field": "certificates", "value_type": type(certificate).__name__},
                )
            if certificate.id in by_id:
                raise PrivacySerializationError(
                    f"Duplicate erasure certificate id {certificate.id!r}",
                    field="certificates",
                    value=certificate.id,
                )
            collected.append(certificate)
            by_id[certificate.id] = certificate
        self._certificates = collected
        self._certificates_by_id = by_id


__all__ = [
    "DataSource",
    "ErasureCertificate",
    "ErasureMode",
    "ErasurePlan",
    "ErasurePlanAction",
    "ErasurePlanEntry",
    "ErasureStatus",
    "ExportManifestEntry",
    "SourceErasureOutcome",
    "SourceExport",
    "SubjectClock",
    "SubjectDataRegistry",
    "SubjectExportBundle",
]

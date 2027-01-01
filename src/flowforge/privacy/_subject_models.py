"""Immutable models for subject exports, erasure plans, and certificates."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from ._common import (
    canonical_json,
    coerce_enum,
    ensure_utc,
    format_utc,
    parse_utc,
    require_bool,
    require_int,
    require_text,
)
from .errors import PrivacySerializationError, PrivacyValidationError

SubjectClock = Callable[[], datetime]


class ErasureMode(StrEnum):
    """Supported subject erasure modes."""

    DELETE = "delete"
    ANONYMIZE = "anonymize"


class ErasureStatus(StrEnum):
    """Per-source outcome status for an erasure run."""

    ERASED = "erased"
    ANONYMIZED = "anonymized"
    SKIPPED_LEGAL_HOLD = "skipped_legal_hold"
    FAILED = "failed"
    PLANNED = "planned"


class ErasurePlanAction(StrEnum):
    """Planned action for one source during an erasure dry run."""

    DELETE = "delete"
    ANONYMIZE = "anonymize"
    SKIP_LEGAL_HOLD = "skip_legal_hold"


@dataclass(frozen=True, slots=True)
class DataSource:
    """A registered subject data source and its export/erasure callables."""

    name: str
    category: str
    exporter: Callable[[str], Any]
    eraser: Callable[[str], Any]
    anonymizer: Callable[[str], Any] | None = None
    legal_hold: bool = False

    def __post_init__(self) -> None:
        require_text(self.name, field_name="name")
        require_text(self.category, field_name="category")
        if not callable(self.exporter):
            raise PrivacyValidationError(
                "DataSource.exporter must be callable",
                details={"field": "exporter", "value_type": type(self.exporter).__name__},
            )
        if not callable(self.eraser):
            raise PrivacyValidationError(
                "DataSource.eraser must be callable",
                details={"field": "eraser", "value_type": type(self.eraser).__name__},
            )
        if self.anonymizer is not None and not callable(self.anonymizer):
            raise PrivacyValidationError(
                "DataSource.anonymizer must be callable or None",
                details={"field": "anonymizer", "value_type": type(self.anonymizer).__name__},
            )
        if not isinstance(self.legal_hold, bool):
            raise PrivacyValidationError(
                "DataSource.legal_hold must be a boolean",
                details={"field": "legal_hold", "value_type": type(self.legal_hold).__name__},
            )


@dataclass(frozen=True, slots=True)
class ExportManifestEntry:
    """Manifest metadata for one exported source."""

    source: str
    category: str
    record_count: int
    exported_at: datetime
    sha256: str

    def __post_init__(self) -> None:
        require_text(self.source, field_name="source")
        require_text(self.category, field_name="category")
        require_int(self.record_count, field_name="record_count", minimum=0)
        require_text(self.sha256, field_name="sha256")
        object.__setattr__(
            self,
            "exported_at",
            ensure_utc(self.exported_at, field_name="exported_at"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the manifest entry to JSON-compatible primitives."""

        return {
            "source": self.source,
            "category": self.category,
            "record_count": self.record_count,
            "exported_at": format_utc(self.exported_at, field_name="exported_at"),
            "sha256": self.sha256,
        }


@dataclass(frozen=True, slots=True)
class SourceExport:
    """Exported data and digest for one source."""

    source: str
    category: str
    record_count: int
    sha256: str
    exported_at: datetime
    data: Any = None
    dry_run: bool = False

    def __post_init__(self) -> None:
        require_text(self.source, field_name="source")
        require_text(self.category, field_name="category")
        require_int(self.record_count, field_name="record_count", minimum=0)
        require_text(self.sha256, field_name="sha256")
        require_bool(self.dry_run, field_name="dry_run")
        object.__setattr__(
            self,
            "exported_at",
            ensure_utc(self.exported_at, field_name="exported_at"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the source export to JSON-compatible primitives."""

        return {
            "source": self.source,
            "category": self.category,
            "record_count": self.record_count,
            "sha256": self.sha256,
            "exported_at": format_utc(self.exported_at, field_name="exported_at"),
            "dry_run": self.dry_run,
            "data": self.data,
        }


@dataclass(frozen=True, slots=True)
class SubjectExportBundle:
    """Aggregated, JSON-serializable subject data export with manifest."""

    subject_id: str
    exported_at: datetime
    dry_run: bool
    sources: tuple[SourceExport, ...]
    manifest: tuple[ExportManifestEntry, ...]

    def __post_init__(self) -> None:
        require_text(self.subject_id, field_name="subject_id")
        require_bool(self.dry_run, field_name="dry_run")
        object.__setattr__(
            self,
            "exported_at",
            ensure_utc(self.exported_at, field_name="exported_at"),
        )
        object.__setattr__(self, "sources", tuple(self.sources))
        object.__setattr__(self, "manifest", tuple(self.manifest))

    @property
    def total_records(self) -> int:
        """Total record count across all sources."""

        return sum(entry.record_count for entry in self.manifest)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the bundle to JSON-compatible primitives."""

        return {
            "subject_id": self.subject_id,
            "exported_at": format_utc(self.exported_at, field_name="exported_at"),
            "dry_run": self.dry_run,
            "total_records": self.total_records,
            "manifest": [entry.to_dict() for entry in self.manifest],
            "sources": [source.to_dict() for source in self.sources],
        }

    def to_json(self) -> str:
        """Serialize the bundle as deterministic JSON."""

        return canonical_json(self.to_dict())


@dataclass(frozen=True, slots=True)
class SourceErasureOutcome:
    """Outcome of erasure processing for one source."""

    source: str
    category: str
    status: ErasureStatus
    mode: ErasureMode
    legal_hold: bool = False
    method: str | None = None
    detail: str | None = None
    error: str | None = None
    error_type: str | None = None

    def __post_init__(self) -> None:
        require_text(self.source, field_name="source")
        require_text(self.category, field_name="category")
        require_bool(self.legal_hold, field_name="legal_hold")
        status = coerce_enum(ErasureStatus, self.status, field_name="status")
        mode = coerce_enum(ErasureMode, self.mode, field_name="mode")
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "mode", mode)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the outcome to JSON-compatible primitives."""

        return {
            "source": self.source,
            "category": self.category,
            "status": self.status.value,
            "mode": self.mode.value,
            "legal_hold": self.legal_hold,
            "method": self.method,
            "detail": self.detail,
            "error": self.error,
            "error_type": self.error_type,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SourceErasureOutcome:
        """Deserialize an outcome from state data."""

        if not isinstance(data, Mapping):
            raise PrivacySerializationError(
                "Erasure outcome must be a mapping",
                field="outcomes",
                value=type(data).__name__,
            )
        try:
            return cls(
                source=data["source"],
                category=data["category"],
                status=data["status"],
                mode=data["mode"],
                legal_hold=data.get("legal_hold", False),
                method=data.get("method"),
                detail=data.get("detail"),
                error=data.get("error"),
                error_type=data.get("error_type"),
            )
        except KeyError as exc:
            raise PrivacySerializationError(
                f"Erasure outcome is missing field {exc.args[0]!r}",
                field="outcomes",
            ) from exc
        except PrivacyValidationError as exc:
            raise PrivacySerializationError(
                "Invalid erasure outcome in state",
                field="outcomes",
                details={"reason": str(exc)},
            ) from exc


@dataclass(frozen=True, slots=True)
class ErasureCertificate:
    """Immutable record of an erasure run stored by the registry."""

    id: str
    subject_id: str
    mode: ErasureMode
    outcomes: tuple[SourceErasureOutcome, ...]
    completed_at: datetime

    def __post_init__(self) -> None:
        require_text(self.id, field_name="id")
        require_text(self.subject_id, field_name="subject_id")
        mode = coerce_enum(ErasureMode, self.mode, field_name="mode")
        object.__setattr__(self, "mode", mode)
        object.__setattr__(
            self,
            "completed_at",
            ensure_utc(self.completed_at, field_name="completed_at"),
        )
        outcomes = tuple(self.outcomes)
        for outcome in outcomes:
            if not isinstance(outcome, SourceErasureOutcome):
                raise PrivacyValidationError(
                    "ErasureCertificate.outcomes must contain SourceErasureOutcome instances",
                    details={"field": "outcomes", "value_type": type(outcome).__name__},
                )
        object.__setattr__(self, "outcomes", outcomes)

    @property
    def subject(self) -> str:
        """Alias for :attr:`subject_id`."""

        return self.subject_id

    @property
    def failed_sources(self) -> tuple[str, ...]:
        """Names of sources whose erasure callable raised."""

        return tuple(
            outcome.source
            for outcome in self.outcomes
            if outcome.status is ErasureStatus.FAILED
        )

    @property
    def skipped_sources(self) -> tuple[str, ...]:
        """Names of sources skipped because of a legal hold."""

        return tuple(
            outcome.source
            for outcome in self.outcomes
            if outcome.status is ErasureStatus.SKIPPED_LEGAL_HOLD
        )

    @property
    def has_failures(self) -> bool:
        """Whether any source failed."""

        return bool(self.failed_sources)

    @property
    def has_skips(self) -> bool:
        """Whether any source was skipped for a legal hold."""

        return bool(self.skipped_sources)

    @property
    def partial_failure(self) -> bool:
        """Whether at least one source failed while another completed."""

        completed = any(
            outcome.status in (ErasureStatus.ERASED, ErasureStatus.ANONYMIZED)
            for outcome in self.outcomes
        )
        return self.has_failures and completed

    @property
    def succeeded(self) -> bool:
        """Whether every source completed without failures or skips."""

        return not self.has_failures and not self.has_skips

    def to_dict(self) -> dict[str, Any]:
        """Serialize the certificate to JSON-compatible primitives."""

        return {
            "id": self.id,
            "subject": self.subject_id,
            "subject_id": self.subject_id,
            "mode": self.mode.value,
            "outcomes": [outcome.to_dict() for outcome in self.outcomes],
            "completed_at": format_utc(self.completed_at, field_name="completed_at"),
            "partial_failure": self.partial_failure,
            "success": self.succeeded,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ErasureCertificate:
        """Deserialize a certificate from state data."""

        if not isinstance(data, Mapping):
            raise PrivacySerializationError(
                "Erasure certificate must be a mapping",
                field="certificates",
                value=type(data).__name__,
            )
        try:
            subject_id = data.get("subject_id", data.get("subject"))
            raw_outcomes = data["outcomes"]
            if not isinstance(raw_outcomes, list):
                raise PrivacySerializationError(
                    "Erasure certificate outcomes must be a list",
                    field="outcomes",
                )
            outcomes = tuple(SourceErasureOutcome.from_dict(item) for item in raw_outcomes)
            return cls(
                id=data["id"],
                subject_id=subject_id,
                mode=data["mode"],
                outcomes=outcomes,
                completed_at=parse_utc(data["completed_at"], field_name="completed_at"),
            )
        except KeyError as exc:
            raise PrivacySerializationError(
                f"Erasure certificate is missing field {exc.args[0]!r}",
                field="certificates",
            ) from exc


@dataclass(frozen=True, slots=True)
class ErasurePlanEntry:
    """Planned erasure action for one source."""

    source: str
    category: str
    action: ErasurePlanAction
    legal_hold: bool
    callable_name: str | None = None

    def __post_init__(self) -> None:
        require_text(self.source, field_name="source")
        require_text(self.category, field_name="category")
        require_bool(self.legal_hold, field_name="legal_hold")
        action = coerce_enum(ErasurePlanAction, self.action, field_name="action")
        object.__setattr__(self, "action", action)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the plan entry to JSON-compatible primitives."""

        return {
            "source": self.source,
            "category": self.category,
            "action": self.action.value,
            "legal_hold": self.legal_hold,
            "callable": self.callable_name,
        }


@dataclass(frozen=True, slots=True)
class ErasurePlan:
    """Dry-run erasure plan without invoking any erasure callables."""

    subject_id: str
    mode: ErasureMode
    generated_at: datetime
    entries: tuple[ErasurePlanEntry, ...]
    dry_run: bool = True

    def __post_init__(self) -> None:
        require_text(self.subject_id, field_name="subject_id")
        mode = coerce_enum(ErasureMode, self.mode, field_name="mode")
        object.__setattr__(self, "mode", mode)
        object.__setattr__(
            self,
            "generated_at",
            ensure_utc(self.generated_at, field_name="generated_at"),
        )
        object.__setattr__(self, "entries", tuple(self.entries))
        require_bool(self.dry_run, field_name="dry_run")

    @property
    def blocked_sources(self) -> tuple[str, ...]:
        """Sources that would be skipped due to legal holds."""

        return tuple(
            entry.source
            for entry in self.entries
            if entry.action is ErasurePlanAction.SKIP_LEGAL_HOLD
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the plan to JSON-compatible primitives."""

        return {
            "subject_id": self.subject_id,
            "mode": self.mode.value,
            "generated_at": format_utc(self.generated_at, field_name="generated_at"),
            "dry_run": self.dry_run,
            "entries": [entry.to_dict() for entry in self.entries],
            "blocked_sources": list(self.blocked_sources),
        }

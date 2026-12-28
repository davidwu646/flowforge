"""Backup export, integrity verification, restore planning, and atomic restore."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from threading import RLock
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ..audit.errors import AuditChainError
from ..audit.models import AuditEvent
from ..audit.store import InMemoryAuditLog
from ..domain.errors import FlowForgeError
from ..domain.models import WorkflowDefinition
from ..engine.models import WorkflowRun
from ..scheduling.cron import CronExpression
from ..scheduling.models import MisfirePolicy, Schedule
from .errors import (
    BackupAtomicityError,
    BackupError,
    BackupIntegrityError,
    BackupRestoreConflictError,
    BackupValidationError,
    BackupVersionError,
)

if TYPE_CHECKING:
    from ..credentials.models import CredentialRecord
    from ..credentials.service import CredentialRepository

BACKUP_FORMAT = "flowforge.backup"
BACKUP_VERSION = 1
MANIFEST_NAME = "manifest.json"
PAYLOAD_NAME = "payload.json"
MAX_BACKUP_BYTES = 64 * 1024 * 1024
MAX_PAGE_SIZE = 500
_SECTION_FILES = {
    "workflows": "workflows.json",
    "runs": "runs.json",
    "schedules": "schedules.json",
    "audit": "audit.json",
    "credentials": "credentials.json",
}
_SECTIONS = frozenset(_SECTION_FILES)
_MANIFEST_FIELDS = frozenset({"format", "version", "created_at", "sections", "audit_head"})
_SECTION_FIELDS = frozenset({"file", "count", "sha256"})
_HEX = frozenset("0123456789abcdef")


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _format_utc(value: datetime) -> str:
    normalized = (
        value.astimezone(timezone.utc)
        if value.tzinfo is not None
        else value.replace(tzinfo=timezone.utc)
    )
    return normalized.isoformat(timespec="microseconds")


def _parse_utc(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise BackupValidationError(
            f"Backup {field_name} must be an ISO-8601 timestamp",
            details={"field": field_name},
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BackupValidationError(
            f"Backup {field_name} must be an ISO-8601 timestamp",
            details={"field": field_name},
        ) from exc
    if parsed.tzinfo is None:
        raise BackupValidationError(
            f"Backup {field_name} must include a timezone offset",
            details={"field": field_name},
        )
    return parsed.astimezone(timezone.utc)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _HEX


def _reject_constant(value: str) -> Any:
    raise ValueError(f"Unsupported JSON constant: {value}")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key")
        result[key] = value
    return result


def _load_object(raw: bytes, *, field_name: str) -> dict[str, Any]:
    try:
        payload = json.loads(
            raw.decode("utf-8"),
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise BackupValidationError(
            f"Backup {field_name} is not valid UTF-8 JSON",
            details={"field": field_name},
        ) from exc
    if not isinstance(payload, dict):
        raise BackupValidationError(
            f"Backup {field_name} must be a JSON object", details={"field": field_name}
        )
    return payload


def _check_fields(
    data: object,
    *,
    field_name: str,
    required: frozenset[str] | set[str],
    optional: frozenset[str] | set[str] = frozenset(),
) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise BackupValidationError(f"Backup {field_name} must be a mapping")
    allowed = set(required) | set(optional)
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise BackupValidationError(
            f"Backup {field_name} contains unknown fields",
            details={"unknown_fields": unknown},
        )
    missing = sorted(set(required) - set(data))
    if missing:
        raise BackupValidationError(
            f"Backup {field_name} is missing required fields",
            details={"missing_fields": missing},
        )
    return data


def _check_int(value: object, *, field_name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise BackupValidationError(
            f"Backup {field_name} must be an integer >= {minimum}",
            details={"field": field_name},
        )
    return value


def _check_sequence(value: object, *, field_name: str) -> Sequence[Any]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise BackupValidationError(f"Backup {field_name} must be a list")
    return value


@dataclass(frozen=True, slots=True)
class BackupManifest:
    """Immutable manifest describing format, timestamp, counts, and digests."""

    version: int
    created_at: datetime
    sections: Mapping[str, Mapping[str, Any]]
    audit_head: Mapping[str, Any]
    format: str = BACKUP_FORMAT

    def __post_init__(self) -> None:
        if self.format != BACKUP_FORMAT:
            raise BackupVersionError(
                "Unsupported backup format",
                supported_version=BACKUP_VERSION,
                actual_version=self.format,
                details={"field": "format"},
            )
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version != BACKUP_VERSION:
            raise BackupVersionError(
                "Unsupported backup version",
                supported_version=BACKUP_VERSION,
                actual_version=self.version,
                details={"field": "version"},
            )
        if not isinstance(self.created_at, datetime):
            raise BackupValidationError("Backup manifest created_at must be a datetime")
        normalized_time = (
            self.created_at.astimezone(timezone.utc)
            if self.created_at.tzinfo is not None
            else self.created_at.replace(tzinfo=timezone.utc)
        )
        object.__setattr__(self, "created_at", normalized_time)
        if not isinstance(self.sections, Mapping):
            raise BackupValidationError("Backup manifest sections must be a mapping")
        missing = sorted(_SECTIONS - set(self.sections))
        if missing:
            raise BackupValidationError(
                "Backup manifest is missing required sections",
                details={"missing_sections": missing},
            )
        unknown = sorted(set(self.sections) - _SECTIONS)
        if unknown:
            raise BackupValidationError(
                "Backup manifest contains unknown sections",
                details={"unknown_sections": unknown},
            )
        normalized: dict[str, dict[str, Any]] = {}
        for name in _SECTION_FILES:
            entry = _check_fields(
                self.sections[name],
                field_name=f"manifest section {name!r}",
                required=_SECTION_FIELDS,
            )
            if entry["file"] != _SECTION_FILES[name]:
                raise BackupValidationError(
                    f"Backup manifest section {name!r} has an unexpected file name",
                    details={"section": name},
                )
            count = _check_int(entry["count"], field_name=f"sections.{name}.count")
            digest = entry["sha256"]
            if not _is_sha256(digest):
                raise BackupIntegrityError(
                    f"Backup manifest section {name!r} has an invalid SHA-256 digest",
                    details={"section": name},
                )
            normalized[name] = {
                "file": _SECTION_FILES[name],
                "count": count,
                "sha256": digest,
            }
        object.__setattr__(self, "sections", normalized)
        if not isinstance(self.audit_head, Mapping):
            raise BackupValidationError("Backup manifest audit_head must be a mapping")
        object.__setattr__(self, "audit_head", dict(self.audit_head))

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "version": self.version,
            "created_at": _format_utc(self.created_at),
            "sections": {name: dict(entry) for name, entry in self.sections.items()},
            "audit_head": dict(self.audit_head),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BackupManifest:
        payload = _check_fields(
            data, field_name="manifest", required=_MANIFEST_FIELDS
        )
        if payload["format"] != BACKUP_FORMAT:
            raise BackupVersionError(
                "Unsupported backup format",
                supported_version=BACKUP_VERSION,
                actual_version=payload["format"],
                details={"field": "format"},
            )
        version = payload["version"]
        if isinstance(version, bool) or not isinstance(version, int) or version != BACKUP_VERSION:
            raise BackupVersionError(
                "Unsupported backup version",
                supported_version=BACKUP_VERSION,
                actual_version=version,
                details={"field": "version"},
            )
        sections = payload["sections"]
        if not isinstance(sections, Mapping):
            raise BackupValidationError("Backup manifest sections must be a mapping")
        unknown_sections = sorted(set(sections) - _SECTIONS)
        if unknown_sections:
            raise BackupValidationError(
                "Backup manifest contains unknown sections",
                details={"unknown_sections": unknown_sections},
            )
        audit_head = payload["audit_head"]
        if not isinstance(audit_head, Mapping):
            raise BackupValidationError("Backup manifest audit_head must be a mapping")
        return cls(
            version=version,
            created_at=_parse_utc(payload["created_at"], field_name="created_at"),
            sections=sections,
            audit_head=audit_head,
        )


@dataclass(frozen=True, slots=True)
class BackupPackage:
    """Validated in-memory backup package."""

    manifest: BackupManifest
    workflows: tuple[WorkflowDefinition, ...]
    runs: tuple[WorkflowRun, ...]
    schedules: tuple[Schedule, ...]
    audit_events: tuple[AuditEvent, ...]
    credentials: tuple[Any, ...]

    def counts(self) -> dict[str, int]:
        return {
            "workflows": len(self.workflows),
            "runs": len(self.runs),
            "schedules": len(self.schedules),
            "audit": len(self.audit_events),
            "credentials": len(self.credentials),
        }


@dataclass(frozen=True, slots=True)
class BackupSummary:
    """Safe export metadata containing no secret material."""

    manifest: BackupManifest
    size: int
    encoding: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest": self.manifest.to_dict(),
            "size": self.size,
            "encoding": self.encoding,
        }


class ConflictPolicy(StrEnum):
    """How restore handles existing records."""

    SKIP = "skip"
    OVERWRITE = "overwrite"
    ERROR = "error"


class RestoreAction(StrEnum):
    CREATE = "create"
    OVERWRITE = "overwrite"
    SKIP = "skip"


@dataclass(frozen=True, slots=True)
class RestoreItem:
    section: str
    record_id: str
    action: RestoreAction

    def to_dict(self) -> dict[str, str]:
        return {
            "section": self.section,
            "record_id": self.record_id,
            "action": self.action.value,
        }


@dataclass(frozen=True, slots=True)
class RestorePlan:
    """Non-mutating preview of a restore operation."""

    policy: ConflictPolicy
    items: tuple[RestoreItem, ...]
    counts: Mapping[str, Mapping[str, int]]
    changed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy.value,
            "changed": self.changed,
            "counts": {name: dict(value) for name, value in self.counts.items()},
            "items": [item.to_dict() for item in self.items],
        }


@dataclass(frozen=True, slots=True)
class RestoreResult:
    """Summary of a previewed or completed restore."""

    plan: RestorePlan
    dry_run: bool
    applied: bool

    def _count(self, action: RestoreAction) -> int:
        return sum(item.action is action for item in self.plan.items)

    @property
    def created(self) -> int:
        return self._count(RestoreAction.CREATE)

    @property
    def overwritten(self) -> int:
        return self._count(RestoreAction.OVERWRITE)

    @property
    def skipped(self) -> int:
        return self._count(RestoreAction.SKIP)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "applied": self.applied,
            "created": self.created,
            "overwritten": self.overwritten,
            "skipped": self.skipped,
            "plan": self.plan.to_dict(),
        }


@runtime_checkable
class BackupClock(Protocol):
    def now(self) -> datetime: ...


@runtime_checkable
class BackupWorkflowSource(Protocol):
    def get(self, workflow_id: str) -> WorkflowDefinition | None: ...
    def save(
        self,
        workflow: WorkflowDefinition,
        *,
        expected_version: int | None = None,
    ) -> int: ...
    def delete(
        self,
        workflow_id: str,
        *,
        expected_version: int | None = None,
    ) -> bool: ...
    def list(self, *, limit: int = 100, offset: int = 0) -> list[WorkflowDefinition]: ...
    def count(self) -> int: ...


@runtime_checkable
class BackupRunSource(Protocol):
    def get(self, run_id: str) -> WorkflowRun | None: ...
    def save(
        self,
        run: WorkflowRun,
        *,
        expected_version: int | None = None,
    ) -> int: ...
    def delete(
        self,
        run_id: str,
        *,
        expected_version: int | None = None,
    ) -> bool: ...
    def list(self, *, limit: int = 100, offset: int = 0) -> list[WorkflowRun]: ...


@runtime_checkable
class BackupScheduleSource(Protocol):
    def add(self, schedule: Schedule) -> None: ...
    def get(self, schedule_id: str) -> Schedule | None: ...
    def remove(self, schedule_id: str) -> bool: ...
    def list(self) -> list[Schedule]: ...


@runtime_checkable
class BackupAuditSource(Protocol):
    def list(self, *, limit: int = 100, offset: int = 0) -> list[AuditEvent]: ...
    def count(self) -> int: ...
    def latest_hash(self) -> str: ...


@runtime_checkable
class BackupAuditSink(BackupAuditSource, Protocol):
    @property
    def anchor_hash(self) -> str: ...
    @property
    def anchor_sequence(self) -> int: ...
    def import_events(self, events: Sequence[AuditEvent]) -> tuple[AuditEvent, ...]: ...


def _schedule_to_dict(schedule: Schedule) -> dict[str, Any]:
    return {
        "schedule_id": schedule.schedule_id,
        "workflow_id": schedule.workflow_id,
        "cron": schedule.cron.expression,
        "timezone": schedule.timezone,
        "enabled": schedule.enabled,
        "misfire_policy": schedule.misfire_policy.value,
        "max_concurrent": schedule.max_concurrent,
    }


def _schedule_from_dict(data: Mapping[str, Any]) -> Schedule:
    payload = _check_fields(
        data,
        field_name="schedule",
        required={
            "schedule_id",
            "workflow_id",
            "cron",
            "timezone",
            "enabled",
            "misfire_policy",
            "max_concurrent",
        },
    )
    cron = payload["cron"]
    if isinstance(cron, CronExpression):
        expression = cron
    elif isinstance(cron, str):
        expression = CronExpression.parse(cron)
    else:
        expression = _invalid("Schedule cron must be a string")
    misfire = payload["misfire_policy"]
    if not isinstance(misfire, (str, MisfirePolicy)):
        _invalid("Schedule misfire_policy is invalid")
    return Schedule(
        schedule_id=payload["schedule_id"],
        workflow_id=payload["workflow_id"],
        cron=expression,
        timezone=payload["timezone"],
        enabled=payload["enabled"],
        misfire_policy=misfire,
        max_concurrent=payload["max_concurrent"],
    )


def _invalid(message: str) -> Any:
    raise BackupValidationError(message)


def _credential_from_dict(data: Mapping[str, Any]) -> Any:
    from ..credentials.models import CredentialRecord, CredentialType, CredentialVersion

    payload = _check_fields(
        data,
        field_name="credential metadata",
        required={
            "name",
            "credential_type",
            "description",
            "current_version",
            "previous_version",
            "rotation_grace_until",
            "expires_at",
            "created_at",
            "updated_at",
            "field_names",
            "versions",
            "revision",
        },
    )
    versions: list[CredentialVersion] = []
    for raw in _check_sequence(payload["versions"], field_name="credential versions"):
        version_data = _check_fields(
            raw,
            field_name="credential version metadata",
            required={"version", "created_at", "field_names", "expires_at", "retired_at"},
        )
        names = _check_sequence(
            version_data["field_names"], field_name="credential version field_names"
        )
        expires_at = version_data["expires_at"]
        retired_at = version_data["retired_at"]
        versions.append(
            CredentialVersion(
                version=version_data["version"],
                created_at=_parse_utc(version_data["created_at"], field_name="versions.created_at"),
                field_names=tuple(names),
                expires_at=None if expires_at is None else _parse_utc(expires_at, field_name="expires_at"),
                retired_at=None if retired_at is None else _parse_utc(retired_at, field_name="retired_at"),
            )
        )
    rotation_grace_until = payload["rotation_grace_until"]
    credential_type = payload["credential_type"]
    if not isinstance(credential_type, (str, CredentialType)):
        _invalid("Credential credential_type is invalid")
    record = CredentialRecord(
        name=payload["name"],
        credential_type=credential_type,
        description=payload["description"],
        current_version=payload["current_version"],
        previous_version=payload["previous_version"],
        rotation_grace_until=(
            None
            if rotation_grace_until is None
            else _parse_utc(rotation_grace_until, field_name="rotation_grace_until")
        ),
        versions=tuple(versions),
        created_at=_parse_utc(payload["created_at"], field_name="created_at"),
        updated_at=_parse_utc(payload["updated_at"], field_name="updated_at"),
        revision=payload["revision"],
    )
    exported_names = _check_sequence(payload["field_names"], field_name="credential field_names")
    if list(exported_names) != list(record.active_version.field_names):
        _invalid("Credential field_names does not match the active version")
    exported_expiry = payload["expires_at"]
    expected_expiry = (
        None
        if exported_expiry is None
        else _format_utc(_parse_utc(exported_expiry, field_name="expires_at"))
    )
    actual_expiry = None if record.expires_at is None else _format_utc(record.expires_at)
    if expected_expiry != actual_expiry:
        _invalid("Credential expires_at does not match the active version")
    return record


def _coerce_policy(policy: ConflictPolicy | str) -> ConflictPolicy:
    if isinstance(policy, ConflictPolicy):
        return policy
    try:
        return ConflictPolicy(policy)
    except (TypeError, ValueError) as exc:
        raise BackupValidationError(
            "Unsupported restore conflict policy",
            details={"field": "policy", "value": str(policy)},
        ) from exc


def _records_equal(section: str, existing: Any, incoming: Any) -> bool:
    if section == "schedules":
        return existing == incoming
    left = existing.to_dict()
    right = incoming.to_dict()
    if section == "credentials":
        left.pop("revision", None)
        right.pop("revision", None)
    return left == right


def _event_dicts(events: Sequence[AuditEvent]) -> list[dict[str, Any]]:
    return [event.to_dict() for event in events]


def _iter_pages(fetch: Any, *, max_items: int) -> list[Any]:
    items: list[Any] = []
    offset = 0
    while offset < max_items:
        limit = min(MAX_PAGE_SIZE, max_items - offset)
        page = list(fetch(limit=limit, offset=offset))
        if not page:
            break
        items.extend(page)
        if len(page) < limit:
            break
        offset += len(page)
    return items


def _section_payload(
    *,
    workflows: Sequence[WorkflowDefinition],
    runs: Sequence[WorkflowRun],
    schedules: Sequence[Schedule],
    audit_events: Sequence[AuditEvent],
    credentials: Sequence[Any],
    audit_head: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    return {
        "workflows": {"items": [item.to_dict() for item in workflows], "head": {}},
        "runs": {"items": [item.to_dict() for item in runs], "head": {}},
        "schedules": {"items": [_schedule_to_dict(item) for item in schedules], "head": {}},
        "audit": {"items": [item.to_dict() for item in audit_events], "head": dict(audit_head)},
        "credentials": {"items": [item.to_dict() for item in credentials], "head": {}},
    }


class BackupService:
    """Portable backup and atomic restore over duck-typed repository ports."""

    def __init__(
        self,
        *,
        workflows: BackupWorkflowSource,
        runs: BackupRunSource,
        schedules: BackupScheduleSource,
        audit: BackupAuditSink,
        credentials: CredentialRepository | None = None,
        clock: BackupClock | None = None,
    ) -> None:
        self._lock = RLock()
        self._workflows = workflows
        self._runs = runs
        self._schedules = schedules
        self._audit = audit
        self._credentials = credentials
        self._clock = clock

    def _now(self) -> datetime:
        value = datetime.now(timezone.utc) if self._clock is None else self._clock.now()
        if not isinstance(value, datetime):
            raise BackupValidationError("Backup clock must return a datetime")
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)

    def _document(self, package: BackupPackage) -> dict[str, Any]:
        payload = _section_payload(
            workflows=package.workflows,
            runs=package.runs,
            schedules=package.schedules,
            audit_events=package.audit_events,
            credentials=package.credentials,
            audit_head=package.manifest.audit_head,
        )
        return {
            "manifest": package.manifest.to_dict(),
            "sections": {name: payload[name]["items"] for name in _SECTION_FILES},
        }

    def export_json(self) -> str:
        """Export one deterministic JSON backup document."""

        with self._lock:
            raw = _canonical_json(self._document(self._collect())).encode("utf-8")
        if len(raw) > MAX_BACKUP_BYTES:
            raise BackupValidationError(
                "Backup exceeds the maximum supported size",
                details={"max_bytes": MAX_BACKUP_BYTES, "size": len(raw)},
            )
        return raw.decode("utf-8")

    def export_zip(self) -> bytes:
        """Export a deterministic ZIP backup with fixed timestamps and ordering."""

        with self._lock:
            package = self._collect()
            document = self._document(package)
            manifest_bytes = _canonical_json(document["manifest"]).encode("utf-8")
            payload_bytes = _canonical_json({"sections": document["sections"]}).encode("utf-8")
            buffer = io.BytesIO()
            with zipfile.ZipFile(
                buffer, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
            ) as archive:
                for name, data in ((MANIFEST_NAME, manifest_bytes), (PAYLOAD_NAME, payload_bytes)):
                    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = 0o100644 << 16
                    archive.writestr(info, data)
            raw = buffer.getvalue()
        if len(raw) > MAX_BACKUP_BYTES:
            raise BackupValidationError(
                "Backup exceeds the maximum supported size",
                details={"max_bytes": MAX_BACKUP_BYTES, "size": len(raw)},
            )
        return raw

    def export_summary(self) -> BackupSummary:
        """Return the current manifest and encoded size without secret values."""

        with self._lock:
            package = self._collect()
            raw = _canonical_json(self._document(package)).encode("utf-8")
        return BackupSummary(manifest=package.manifest, size=len(raw), encoding="json")

    def _collect(self) -> BackupPackage:
        workflows = self._load_workflows()
        runs = self._load_runs()
        schedules = sorted(self._schedules.list(), key=lambda item: item.schedule_id)
        audit_events = self._load_audit_events()
        credentials = self._load_credentials()
        audit_head = {
            "anchor_hash": self._audit.anchor_hash,
            "anchor_sequence": self._audit.anchor_sequence,
            "latest_hash": self._audit.latest_hash(),
            "count": self._audit.count(),
        }
        payloads = _section_payload(
            workflows=workflows,
            runs=runs,
            schedules=schedules,
            audit_events=audit_events,
            credentials=credentials,
            audit_head=audit_head,
        )
        sections: dict[str, dict[str, Any]] = {}
        for name, filename in _SECTION_FILES.items():
            raw = _canonical_json(payloads[name]).encode("utf-8")
            sections[name] = {
                "file": filename,
                "count": len(payloads[name]["items"]),
                "sha256": _sha256(raw),
            }
        manifest = BackupManifest(
            version=BACKUP_VERSION,
            created_at=self._now(),
            sections=sections,
            audit_head=audit_head,
        )
        return BackupPackage(
            manifest=manifest,
            workflows=tuple(workflows),
            runs=tuple(runs),
            schedules=tuple(schedules),
            audit_events=tuple(audit_events),
            credentials=tuple(credentials),
        )

    def _inventory_count(self, section: str) -> int:
        if section == "runs":
            count = getattr(self._runs, "count", None)
            if count is not None:
                return _check_int(count(), field_name="runs.count")
            return len(list(self._runs.list(limit=MAX_PAGE_SIZE, offset=0)))
        source = self._workflows if section == "workflows" else self._audit
        return _check_int(source.count(), field_name=f"{section}.count")

    def _load_workflows(self) -> list[WorkflowDefinition]:
        return _iter_pages(self._workflows.list, max_items=self._inventory_count("workflows"))

    def _load_runs(self) -> list[WorkflowRun]:
        return _iter_pages(self._runs.list, max_items=self._inventory_count("runs"))

    def _load_audit_events(self) -> list[AuditEvent]:
        return _iter_pages(self._audit.list, max_items=self._inventory_count("audit"))

    def _load_credentials(self) -> list[Any]:
        if self._credentials is None:
            return []
        records: list[Any] = []
        offset = 0
        while True:
            page = list(self._credentials.list(limit=MAX_PAGE_SIZE, offset=offset))
            records.extend(page)
            if len(page) < MAX_PAGE_SIZE:
                break
            offset += len(page)
        return sorted(records, key=lambda item: item.name)

    def parse(self, data: str | bytes | bytearray) -> BackupPackage:
        """Validate a JSON document or ZIP package transparently."""

        if isinstance(data, str):
            raw = data.encode("utf-8")
        elif isinstance(data, (bytes, bytearray)):
            raw = bytes(data)
        else:
            raise BackupValidationError("Backup data must be JSON text or bytes")
        if raw.startswith(b"PK"):
            return self.parse_zip(raw)
        return self.parse_json(raw)

    def parse_json(self, document: str | bytes) -> BackupPackage:
        """Validate a JSON backup completely before returning it."""

        raw = document.encode("utf-8") if isinstance(document, str) else document
        if not isinstance(raw, (bytes, bytearray)):
            raise BackupValidationError("Backup document must be JSON text or bytes")
        if len(raw) > MAX_BACKUP_BYTES:
            raise BackupValidationError(
                "Backup exceeds the maximum supported size",
                details={"max_bytes": MAX_BACKUP_BYTES, "size": len(raw)},
            )
        payload = _load_object(bytes(raw), field_name="document")
        data = _check_fields(
            payload, field_name="document", required={"manifest", "sections"}
        )
        manifest = self._validate_manifest(data["manifest"])
        sections = self._validate_sections(data["sections"])
        self._verify_sections(manifest, sections)
        return self._decode(manifest, sections)

    def parse_zip(self, archive: str | bytes | bytearray) -> BackupPackage:
        """Validate a ZIP backup completely before returning it."""

        raw = archive.encode("utf-8") if isinstance(archive, str) else bytes(archive)
        if len(raw) > MAX_BACKUP_BYTES:
            raise BackupValidationError(
                "Backup exceeds the maximum supported size",
                details={"max_bytes": MAX_BACKUP_BYTES, "size": len(raw)},
            )
        try:
            with zipfile.ZipFile(io.BytesIO(raw), mode="r") as bundle:
                names = bundle.namelist()
                if len(names) != 2 or sorted(names) != [MANIFEST_NAME, PAYLOAD_NAME]:
                    raise BackupIntegrityError(
                        "Backup ZIP must contain exactly manifest.json and payload.json",
                        details={"entries": sorted(names)},
                    )
                if any(info.file_size > MAX_BACKUP_BYTES for info in bundle.infolist()):
                    raise BackupValidationError("Backup ZIP entry exceeds the maximum size")
                manifest_raw = self._read_entry(bundle, MANIFEST_NAME)
                payload_raw = self._read_entry(bundle, PAYLOAD_NAME)
        except BackupError:
            raise
        except (zipfile.BadZipFile, OSError) as exc:
            raise BackupIntegrityError(
                "Backup ZIP archive is malformed or unreadable",
                details={"reason": "invalid_zip"},
            ) from exc
        if len(manifest_raw) + len(payload_raw) > MAX_BACKUP_BYTES:
            raise BackupValidationError("Backup ZIP decompressed size exceeds the maximum size")
        manifest_data = _load_object(manifest_raw, field_name=MANIFEST_NAME)
        manifest = self._validate_manifest(manifest_data)
        payload = _load_object(payload_raw, field_name=PAYLOAD_NAME)
        data = _check_fields(payload, field_name="payload", required={"sections"})
        sections = self._validate_sections(data["sections"])
        self._verify_sections(manifest, sections)
        return self._decode(manifest, sections)

    def _read_entry(self, archive: zipfile.ZipFile, name: str) -> bytes:
        with archive.open(name, "r") as handle:
            data = handle.read(MAX_BACKUP_BYTES + 1)
        if len(data) > MAX_BACKUP_BYTES:
            raise BackupValidationError(
                "Backup ZIP entry exceeds the maximum supported size",
                details={"entry": name},
            )
        return data

    def _validate_manifest(self, raw: object) -> BackupManifest:
        if not isinstance(raw, Mapping):
            raise BackupValidationError("Backup manifest must be an object")
        return BackupManifest.from_dict(raw)

    def _validate_sections(self, raw: object) -> dict[str, list[Any]]:
        if not isinstance(raw, Mapping):
            raise BackupValidationError("Backup sections must be an object")
        unknown = sorted(set(raw) - _SECTIONS)
        if unknown:
            raise BackupValidationError(
                "Backup contains unknown sections", details={"unknown_sections": unknown}
            )
        missing = sorted(_SECTIONS - set(raw))
        if missing:
            raise BackupValidationError(
                "Backup is missing required sections", details={"missing_sections": missing}
            )
        sections: dict[str, list[Any]] = {}
        for name in _SECTION_FILES:
            if not isinstance(raw[name], list):
                raise BackupValidationError(
                    f"Backup section {name!r} must be a list", details={"section": name}
                )
            sections[name] = raw[name]
        return sections

    def _verify_sections(
        self, manifest: BackupManifest, sections: Mapping[str, Sequence[Any]]
    ) -> None:
        for name in _SECTION_FILES:
            raw_section = _canonical_json(
                {
                    "items": list(sections[name]),
                    "head": manifest.audit_head if name == "audit" else {},
                }
            ).encode("utf-8")
            self._verify_digest(manifest, name, raw_section)

    def _verify_digest(self, manifest: BackupManifest, name: str, raw: bytes) -> None:
        expected = manifest.sections[name]["sha256"]
        actual = _sha256(raw)
        if actual != expected:
            raise BackupIntegrityError(
                f"Backup section {name!r} failed SHA-256 verification",
                details={"section": name, "expected": expected, "actual": actual},
            )

    def _decode(
        self, manifest: BackupManifest, sections: Mapping[str, list[Any]]
    ) -> BackupPackage:
        for name in _SECTION_FILES:
            actual = len(sections[name])
            expected = manifest.sections[name]["count"]
            if actual != expected:
                raise BackupIntegrityError(
                    f"Backup section {name!r} count does not match manifest",
                    details={"section": name, "expected": expected, "actual": actual},
                )
        workflows = tuple(
            self._convert(f"workflows[{i}]", WorkflowDefinition.from_dict, raw)
            for i, raw in enumerate(sections["workflows"])
        )
        runs = tuple(
            self._convert(f"runs[{i}]", WorkflowRun.from_dict, raw)
            for i, raw in enumerate(sections["runs"])
        )
        schedules = tuple(
            self._convert(f"schedules[{i}]", _schedule_from_dict, raw)
            for i, raw in enumerate(sections["schedules"])
        )
        audit_events = tuple(
            self._convert(f"audit[{i}]", AuditEvent.from_dict, raw)
            for i, raw in enumerate(sections["audit"])
        )
        credentials = tuple(
            self._convert(f"credentials[{i}]", _credential_from_dict, raw)
            for i, raw in enumerate(sections["credentials"])
        )
        self._validate_unique("workflows", [item.id for item in workflows])
        self._validate_unique("runs", [item.run_id for item in runs])
        self._validate_unique("schedules", [item.schedule_id for item in schedules])
        self._validate_unique("credentials", [item.name for item in credentials])
        self._validate_audit(manifest, audit_events)
        return BackupPackage(
            manifest=manifest,
            workflows=workflows,
            runs=runs,
            schedules=schedules,
            audit_events=audit_events,
            credentials=credentials,
        )

    def _convert(self, field_name: str, converter: Any, raw: Any) -> Any:
        try:
            return converter(raw)
        except FlowForgeError as exc:
            raise BackupValidationError(
                f"Backup {field_name} is invalid",
                details={"field": field_name, "reason": exc.code},
            ) from exc
        except (TypeError, ValueError) as exc:
            raise BackupValidationError(
                f"Backup {field_name} is invalid",
                details={"field": field_name, "reason": type(exc).__name__},
            ) from exc

    def _validate_unique(self, section: str, identifiers: Sequence[str]) -> None:
        seen: set[str] = set()
        for identifier in identifiers:
            if identifier in seen:
                raise BackupIntegrityError(
                    f"Backup section {section!r} contains duplicate identifiers",
                    details={"section": section, "record_id": identifier},
                )
            seen.add(identifier)

    def _validate_audit(
        self, manifest: BackupManifest, events: Sequence[AuditEvent]
    ) -> None:
        head = manifest.audit_head
        anchor_hash = head.get("anchor_hash")
        anchor_sequence = head.get("anchor_sequence")
        latest_hash = head.get("latest_hash")
        count = head.get("count")
        if not _is_sha256(anchor_hash) or not _is_sha256(latest_hash):
            raise BackupIntegrityError("Backup audit_head contains invalid hashes")
        if (
            isinstance(anchor_sequence, bool)
            or not isinstance(anchor_sequence, int)
            or anchor_sequence < 0
        ):
            raise BackupIntegrityError("Backup audit_head contains an invalid sequence")
        if anchor_sequence == 0 and anchor_hash != "0" * 64:
            raise BackupIntegrityError("Backup audit anchor is inconsistent")
        if isinstance(count, bool) or not isinstance(count, int) or count != len(events):
            raise BackupIntegrityError(
                "Backup audit count does not match manifest head",
                details={"expected": count, "actual": len(events)},
            )
        if not events:
            if latest_hash != anchor_hash:
                raise BackupIntegrityError("Backup empty audit chain head is inconsistent")
            return
        verifier = InMemoryAuditLog(
            anchor_hash=anchor_hash, anchor_sequence=anchor_sequence
        )
        try:
            verifier.verify_chain_with_anchor(
                events, anchor_hash=anchor_hash, anchor_sequence=anchor_sequence
            )
        except AuditChainError as exc:
            raise BackupIntegrityError(
                "Backup audit hash chain failed verification",
                details={"reason": exc.reason, "sequence": exc.sequence},
            ) from exc
        if events[-1].event_hash != latest_hash:
            raise BackupIntegrityError("Backup audit head does not match final event")

    def plan_restore(
        self,
        package: BackupPackage,
        *,
        policy: ConflictPolicy | str = ConflictPolicy.SKIP,
    ) -> RestorePlan:
        """Compute a non-mutating restore preview."""

        if not isinstance(package, BackupPackage):
            raise BackupValidationError("package must be a BackupPackage")
        normalized_policy = _coerce_policy(policy)
        if package.credentials and self._credentials is None:
            raise BackupValidationError(
                "Backup contains credentials but no credential repository was configured"
            )
        items: list[RestoreItem] = []
        counts: dict[str, dict[str, int]] = {}
        sections = (
            ("workflows", package.workflows),
            ("runs", package.runs),
            ("schedules", package.schedules),
            ("credentials", package.credentials),
        )
        for section, records in sections:
            section_counts = {"create": 0, "overwrite": 0, "skip": 0}
            for record in records:
                record_id = getattr(
                    record,
                    ("id", "run_id", "schedule_id", "name")[
                        ("workflows", "runs", "schedules", "credentials").index(section)
                    ],
                )
                existing = self._existing(section, record_id)
                if existing is None:
                    action = RestoreAction.CREATE
                elif normalized_policy is ConflictPolicy.ERROR:
                    raise BackupRestoreConflictError(
                        section=section,
                        record_id=record_id,
                        policy=normalized_policy.value,
                    )
                elif _records_equal(section, existing, record) or normalized_policy is ConflictPolicy.SKIP:
                    action = RestoreAction.SKIP
                else:
                    action = RestoreAction.OVERWRITE
                items.append(RestoreItem(section, record_id, action))
                section_counts[action.value] += 1
            counts[section] = section_counts
        audit_actions = self._plan_audit(package, policy=normalized_policy)
        audit_counts = {"create": 0, "overwrite": 0, "skip": 0}
        for event, action in audit_actions:
            items.append(RestoreItem("audit", f"event:{event.sequence}", action))
            audit_counts[action.value] += 1
        counts["audit"] = audit_counts
        return RestorePlan(
            policy=normalized_policy,
            items=tuple(items),
            counts=counts,
            changed=any(item.action is not RestoreAction.SKIP for item in items),
        )

    def _plan_audit(
        self, package: BackupPackage, *, policy: ConflictPolicy
    ) -> list[tuple[AuditEvent, RestoreAction]]:
        events = package.audit_events
        if not events:
            return []
        current = self._load_audit_events()
        head = package.manifest.audit_head
        anchors_match = (
            self._audit.anchor_hash == head["anchor_hash"]
            and self._audit.anchor_sequence == head["anchor_sequence"]
        )
        current_dicts = _event_dicts(current)
        event_dicts = _event_dicts(events)
        if anchors_match and current_dicts == event_dicts:
            if policy is ConflictPolicy.ERROR:
                raise BackupRestoreConflictError(section="audit", record_id="chain", policy=policy.value)
            return [(event, RestoreAction.SKIP) for event in events]
        if not current and anchors_match:
            return [(event, RestoreAction.CREATE) for event in events]
        if anchors_match and current_dicts == event_dicts[: len(current)]:
            if policy is ConflictPolicy.ERROR:
                raise BackupRestoreConflictError(section="audit", record_id="chain", policy=policy.value)
            return [
                *[(event, RestoreAction.SKIP) for event in events[: len(current)]],
                *[(event, RestoreAction.CREATE) for event in events[len(current) :]],
            ]
        if policy is ConflictPolicy.SKIP:
            return [(event, RestoreAction.SKIP) for event in events]
        raise BackupRestoreConflictError(section="audit", record_id="chain", policy=policy.value)

    def _existing(self, section: str, record_id: str) -> Any | None:
        if section == "workflows":
            return self._workflows.get(record_id)
        if section == "runs":
            return self._runs.get(record_id)
        if section == "schedules":
            return self._schedules.get(record_id)
        if self._credentials is None:
            return None
        return self._credentials.get(record_id)

    def restore(
        self,
        package_or_data: BackupPackage | str | bytes | bytearray,
        *,
        policy: ConflictPolicy | str = ConflictPolicy.SKIP,
        dry_run: bool = False,
    ) -> RestoreResult:
        """Preview or atomically restore a backup package."""

        package = (
            package_or_data
            if isinstance(package_or_data, BackupPackage)
            else self.parse(package_or_data)
        )
        if not isinstance(dry_run, bool):
            raise BackupValidationError("dry_run must be a boolean")
        if dry_run:
            with self._lock:
                plan = self.plan_restore(package, policy=policy)
            return RestoreResult(plan=plan, dry_run=True, applied=False)
        with self._lock:
            plan = self.plan_restore(package, policy=policy)
            snapshot = self._snapshot()
            try:
                self._apply(package, plan)
            except Exception as exc:
                try:
                    self._rollback(snapshot)
                except Exception as rollback_exc:
                    raise BackupAtomicityError(
                        "Restore failed and rollback could not be completed safely",
                        details={
                            "restore_error": type(exc).__name__,
                            "rollback_error": type(rollback_exc).__name__,
                        },
                    ) from rollback_exc
                if isinstance(exc, BackupError):
                    raise
                raise BackupError(
                    "Restore failed and was rolled back",
                    details={"error_type": type(exc).__name__},
                ) from exc
            return RestoreResult(plan=plan, dry_run=False, applied=True)

    def _snapshot(self) -> dict[str, Any]:
        return {
            "workflows": self._load_workflows(),
            "runs": self._load_runs(),
            "schedules": sorted(self._schedules.list(), key=lambda item: item.schedule_id),
            "audit_events": self._load_audit_events(),
            "credentials": self._load_credentials(),
        }

    def _apply(self, package: BackupPackage, plan: RestorePlan) -> None:
        actions = {(item.section, item.record_id): item.action for item in plan.items}
        for workflow in package.workflows:
            if actions[("workflows", workflow.id)] is not RestoreAction.SKIP:
                self._workflows.save(workflow, expected_version=None)
        for run in package.runs:
            if actions[("runs", run.run_id)] is not RestoreAction.SKIP:
                self._runs.save(run, expected_version=None)
        for schedule in package.schedules:
            if actions[("schedules", schedule.schedule_id)] is not RestoreAction.SKIP:
                self._schedules.remove(schedule.schedule_id)
                self._schedules.add(schedule)
        for record in package.credentials:
            if actions[("credentials", record.name)] is not RestoreAction.SKIP:
                assert self._credentials is not None
                self._credentials.save(record, expected_version=None)
        audit_actions = {
            item.record_id: item.action
            for item in plan.items
            if item.section == "audit"
        }
        if any(action is not RestoreAction.SKIP for action in audit_actions.values()):
            self._restore_audit(package)

    def _restore_audit(self, package: BackupPackage) -> None:
        events = package.audit_events
        if not events:
            return
        head = package.manifest.audit_head
        if (
            self._audit.anchor_hash != head["anchor_hash"]
            or self._audit.anchor_sequence != head["anchor_sequence"]
        ):
            raise BackupRestoreConflictError(
                section="audit", record_id="anchor", policy="audit_append_only"
            )
        current = self._load_audit_events()
        if _event_dicts(current) == _event_dicts(events):
            return
        if _event_dicts(current) != _event_dicts(events[: len(current)]):
            raise BackupRestoreConflictError(
                section="audit", record_id="chain", policy="audit_append_only"
            )
        self._audit.import_events(events[len(current) :])

    def _rollback(self, snapshot: Mapping[str, Any]) -> None:
        current_workflows = {item.id: item for item in self._load_workflows()}
        keep_workflows = {item.id for item in snapshot["workflows"]}
        for workflow_id in set(current_workflows) - keep_workflows:
            self._workflows.delete(workflow_id, expected_version=None)
        for item in snapshot["workflows"]:
            if current_workflows.get(item.id) != item:
                self._workflows.save(item, expected_version=None)

        current_runs = {item.run_id: item for item in self._load_runs()}
        keep_runs = {item.run_id for item in snapshot["runs"]}
        for run_id in set(current_runs) - keep_runs:
            self._runs.delete(run_id, expected_version=None)
        for item in snapshot["runs"]:
            current = current_runs.get(item.run_id)
            if current is None or current.to_dict() != item.to_dict():
                self._runs.save(item, expected_version=None)

        current_schedules = {item.schedule_id: item for item in self._schedules.list()}
        snapshot_schedules = {item.schedule_id: item for item in snapshot["schedules"]}
        for schedule_id in set(current_schedules) - set(snapshot_schedules):
            self._schedules.remove(schedule_id)
        for schedule in snapshot["schedules"]:
            if current_schedules.get(schedule.schedule_id) != schedule:
                self._schedules.remove(schedule.schedule_id)
                self._schedules.add(schedule)

        if self._credentials is not None:
            current_credentials = {item.name: item for item in self._load_credentials()}
            snapshot_credentials = {item.name: item for item in snapshot["credentials"]}
            for name in set(current_credentials) - set(snapshot_credentials):
                self._credentials.delete(name, expected_version=None)
            for name, item in snapshot_credentials.items():
                if current_credentials.get(name) != item:
                    self._credentials.save(item, expected_version=None)

        current_events = self._load_audit_events()
        expected_events = snapshot["audit_events"]
        if (
            len(current_events) != len(expected_events)
            or _event_dicts(current_events) != _event_dicts(expected_events)
            or self._audit.latest_hash()
            != (expected_events[-1].event_hash if expected_events else self._audit.anchor_hash)
        ):
            raise BackupAtomicityError(
                "Audit log changed during a failed restore and cannot be safely rewound"
            )


__all__ = [
    "BACKUP_FORMAT",
    "BACKUP_VERSION",
    "MANIFEST_NAME",
    "MAX_BACKUP_BYTES",
    "PAYLOAD_NAME",
    "BackupAtomicityError",
    "BackupAuditSink",
    "BackupAuditSource",
    "BackupClock",
    "BackupError",
    "BackupIntegrityError",
    "BackupManifest",
    "BackupPackage",
    "BackupRestoreConflictError",
    "BackupRunSource",
    "BackupScheduleSource",
    "BackupService",
    "BackupSummary",
    "BackupValidationError",
    "BackupVersionError",
    "BackupWorkflowSource",
    "ConflictPolicy",
    "RestoreAction",
    "RestoreItem",
    "RestorePlan",
    "RestoreResult",
]

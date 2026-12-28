"""Credential CRUD, versioned rotation, runtime references, and expiry queries."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import Any, Protocol, runtime_checkable

from ..persistence.protocols import SecretVault
from .errors import (
    CredentialAlreadyExistsError,
    CredentialAuditError,
    CredentialConflictError,
    CredentialError,
    CredentialExpiredError,
    CredentialNotFoundError,
    CredentialRepositoryError,
    CredentialResolutionError,
    CredentialValidationError,
    CredentialVaultError,
    CredentialVersionNotFoundError,
    CredentialVersionRetiredError,
)
from .models import (
    CREDENTIAL_TOKEN_PATTERN,
    MAX_CREDENTIAL_DESCRIPTION_LENGTH,
    CredentialFieldSchema,
    CredentialRecord,
    CredentialType,
    CredentialVersion,
    ResolvedCredential,
    coerce_credential_type,
    ensure_utc,
    parse_credential_reference,
    redact_credential_values,
    validate_credential_fields,
    validate_credential_name,
    validate_custom_schema,
)

VAULT_KEY_PREFIX = "flowforge.credential"
MAX_VAULT_KEY_LENGTH = 128
DEFAULT_ROTATION_GRACE_PERIOD = timedelta(hours=24)
MAX_ROTATION_GRACE_PERIOD = timedelta(days=30)
DEFAULT_EXPIRY_WINDOW = timedelta(days=7)
CREDENTIAL_CREATED_ACTION = "credential.created"
CREDENTIAL_UPDATED_ACTION = "credential.updated"
CREDENTIAL_DELETED_ACTION = "credential.deleted"
CREDENTIAL_ROTATED_ACTION = "credential.rotated"
CREDENTIAL_ROTATION_COMPLETED_ACTION = "credential.rotation_completed"

_PAGE_SIZE = 500
_MAX_TEXT_LENGTH = 256


class _UnsetType:
    __slots__ = ()


_UNSET = _UnsetType()


@runtime_checkable
class CredentialRepository(Protocol):
    """Persistence port for credential metadata (never secret values)."""

    def get(self, name: str) -> CredentialRecord | None: ...

    def save(
        self,
        record: CredentialRecord,
        *,
        expected_version: int | None = None,
    ) -> int: ...

    def delete(
        self,
        name: str,
        *,
        expected_version: int | None = None,
    ) -> bool: ...

    def list(
        self,
        *,
        credential_type: CredentialType | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[CredentialRecord]: ...


@runtime_checkable
class MutableSecretVault(Protocol):
    """Writable extension of :class:`SecretVault` needed for CRUD and rotation."""

    def get(self, name: str) -> str: ...

    def set(self, name: str, value: str) -> None: ...

    def delete(self, name: str) -> bool: ...


@runtime_checkable
class CredentialClock(Protocol):
    """Minimal clock surface used by the credential service."""

    def now(self) -> datetime: ...


@runtime_checkable
class CredentialAuditSink(Protocol):
    """Duck-typed audit sink compatible with ``InMemoryAuditLog.append``."""

    def append(
        self,
        actor_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        outcome: Any,
        request_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> Any: ...


def credential_vault_key(name: str, version: int) -> str:
    """Return the deterministic vault key holding one serialized version."""

    normalized_name = validate_credential_name(name)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise CredentialValidationError(
            "Credential version must be a positive integer",
            details={"field": "version"},
        )
    key = f"{VAULT_KEY_PREFIX}.{normalized_name}.v{version}"
    if len(key) > MAX_VAULT_KEY_LENGTH:
        raise CredentialValidationError(
            "Credential vault key exceeds the maximum length",
            details={"field": "name"},
        )
    return key


def _validate_pagination(limit: int, offset: int) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise CredentialValidationError(
            "limit must be an integer between 1 and 1000",
            details={"field": "limit"},
        )
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise CredentialValidationError(
            "offset must be a non-negative integer",
            details={"field": "offset"},
        )
    return limit, offset


def _validate_text(
    value: object,
    *,
    field_name: str,
    required: bool = False,
    max_length: int = _MAX_TEXT_LENGTH,
    allow_nul: bool = False,
) -> str | None:
    if value is None and not required:
        return None
    if (
        not isinstance(value, str)
        or (required and not value.strip())
        or len(value) > max_length
        or (not allow_nul and "\x00" in value)
        or (required and any(ord(char) < 32 for char in value))
    ):
        raise CredentialValidationError(
            f"{field_name} must be a bounded string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


class InMemoryCredentialRepository:
    """Thread-safe metadata repository with optimistic concurrency checks."""

    def __init__(self, records: Mapping[str, CredentialRecord] | None = None) -> None:
        self._lock = RLock()
        self._records: dict[str, CredentialRecord] = {}
        self._revisions: dict[str, int] = {}
        for name, record in (records or {}).items():
            normalized = validate_credential_name(name)
            if not isinstance(record, CredentialRecord) or record.name != normalized:
                raise CredentialValidationError(
                    "Initial credential records must match their mapping keys",
                    details={"field": "records"},
                )
            revision = max(1, record.revision)
            self._records[normalized] = replace(record, revision=revision)
            self._revisions[normalized] = revision

    def get(self, name: str) -> CredentialRecord | None:
        with self._lock:
            return self._records.get(validate_credential_name(name))

    def save(
        self,
        record: CredentialRecord,
        *,
        expected_version: int | None = None,
    ) -> int:
        if not isinstance(record, CredentialRecord):
            raise CredentialValidationError(
                "save expects a CredentialRecord",
                details={"record_type": type(record).__name__},
            )
        with self._lock:
            actual = self._revisions.get(record.name, 0)
            if expected_version is not None and expected_version != actual:
                raise CredentialConflictError(
                    record.name,
                    expected_revision=expected_version,
                    actual_revision=actual,
                )
            revision = actual + 1
            self._records[record.name] = replace(record, revision=revision)
            self._revisions[record.name] = revision
            return revision

    def delete(self, name: str, *, expected_version: int | None = None) -> bool:
        normalized = validate_credential_name(name)
        with self._lock:
            actual = self._revisions.get(normalized, 0)
            if expected_version is not None and expected_version != actual:
                raise CredentialConflictError(
                    normalized,
                    expected_revision=expected_version,
                    actual_revision=actual,
                )
            existed = self._records.pop(normalized, None) is not None
            self._revisions.pop(normalized, None)
            return existed

    def list(
        self,
        *,
        credential_type: CredentialType | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[CredentialRecord]:
        normalized_limit, normalized_offset = _validate_pagination(limit, offset)
        normalized_type = (
            None if credential_type is None else coerce_credential_type(credential_type)
        )
        with self._lock:
            records = [
                self._records[name]
                for name in sorted(self._records)
                if normalized_type is None
                or self._records[name].credential_type is normalized_type
            ]
            return records[normalized_offset : normalized_offset + normalized_limit]

    def __repr__(self) -> str:
        with self._lock:
            return f"InMemoryCredentialRepository(count={len(self._records)})"


class CredentialService:
    """Manage credential metadata and secret values over an injected vault.

    The repository stores only non-secret metadata. Each version is serialized
    as one vault value so rotation keeps old and new key material alive during
    the grace window.
    """

    def __init__(
        self,
        vault: SecretVault,
        repository: CredentialRepository | None = None,
        *,
        audit_log: CredentialAuditSink | None = None,
        clock: CredentialClock | Callable[[], datetime] | None = None,
        custom_schema: Mapping[str, CredentialFieldSchema] | None = None,
    ) -> None:
        if not callable(getattr(vault, "get", None)):
            raise CredentialVaultError(reason="invalid_vault")
        repository = repository or InMemoryCredentialRepository()
        if any(
            not callable(getattr(repository, op, None))
            for op in ("get", "save", "delete", "list")
        ):
            raise CredentialRepositoryError(reason="invalid_repository")
        if clock is not None and not callable(clock) and not callable(getattr(clock, "now", None)):
            raise CredentialValidationError(
                "clock must be callable or expose now()", details={"field": "clock"}
            )
        self._vault = vault
        self._repository = repository
        self._audit_log = audit_log
        self._clock = clock
        self._custom_schema = (
            None if custom_schema is None else validate_custom_schema(custom_schema)
        )
        self._lock = RLock()

    def create(
        self,
        name: str,
        credential_type: CredentialType | str,
        fields: Mapping[str, str],
        *,
        description: str = "",
        expires_at: datetime | None = None,
        actor_id: str = "system",
        request_id: str | None = None,
        now: datetime | None = None,
    ) -> CredentialRecord:
        """Create version 1 of a credential and persist its fields in the vault."""

        normalized_name = validate_credential_name(name)
        normalized_type = coerce_credential_type(credential_type)
        normalized_fields = validate_credential_fields(
            normalized_type, fields, custom_schema=self._custom_schema
        )
        normalized_description = _validate_text(
            description,
            field_name="description",
            max_length=MAX_CREDENTIAL_DESCRIPTION_LENGTH,
            allow_nul=False,
        )
        assert normalized_description is not None
        normalized_expiry = (
            None if expires_at is None else ensure_utc(expires_at, field_name="expires_at")
        )
        actor = _validate_text(actor_id, field_name="actor_id", required=True)
        actor = actor.strip() if actor else ""
        request = _validate_text(request_id, field_name="request_id")
        timestamp = self._now(now)
        with self._lock:
            if self._repo("get", normalized_name) is not None:
                raise CredentialAlreadyExistsError(normalized_name)
            version = CredentialVersion(
                1, timestamp, tuple(sorted(normalized_fields)), normalized_expiry
            )
            record = CredentialRecord(
                name=normalized_name,
                credential_type=normalized_type,
                created_at=timestamp,
                updated_at=timestamp,
                current_version=1,
                versions=(version,),
                description=normalized_description,
                revision=0,
            )
            self._write_vault_raw(normalized_name, 1, self._serialize(fields=normalized_fields))
            try:
                revision = self._repo("save", record, expected_version=None, name=normalized_name)
            except BaseException:
                self._best_effort(lambda: self._delete_vault_key(normalized_name, 1))
                raise
            stored = replace(record, revision=revision)
        self._emit_audit(
            CREDENTIAL_CREATED_ACTION, stored, actor, request, timestamp,
            {"version": 1, "field_names": list(stored.active_version.field_names)},
        )
        return stored

    create_credential = create

    def get(self, name: str) -> CredentialRecord:
        """Return safe metadata for one credential, or raise not-found."""

        normalized_name = validate_credential_name(name)
        with self._lock:
            record = self._repo("get", normalized_name)
            if record is None:
                raise CredentialNotFoundError(normalized_name)
            return record

    get_credential = get

    def list(
        self,
        *,
        credential_type: CredentialType | str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[CredentialRecord]:
        """List safe credential metadata with optional type filtering."""

        normalized_limit, normalized_offset = _validate_pagination(limit, offset)
        normalized_type = (
            None if credential_type is None else coerce_credential_type(credential_type)
        )
        with self._lock:
            return self._repo(
                "list",
                credential_type=normalized_type,
                limit=normalized_limit,
                offset=normalized_offset,
            )

    list_credentials = list

    def update(
        self,
        name: str,
        fields: Mapping[str, str] | None = None,
        *,
        description: str | _UnsetType = _UNSET,
        expires_at: datetime | None | _UnsetType = _UNSET,
        actor_id: str = "system",
        request_id: str | None = None,
        now: datetime | None = None,
    ) -> CredentialRecord:
        """Update metadata and/or merge changed fields into the current version."""

        normalized_name = validate_credential_name(name)
        actor = _validate_text(actor_id, field_name="actor_id", required=True)
        actor = actor.strip() if actor else ""
        request = _validate_text(request_id, field_name="request_id")
        new_description = (
            None
            if description is _UNSET
            else _validate_text(
                description,
                field_name="description",
                max_length=MAX_CREDENTIAL_DESCRIPTION_LENGTH,
            )
        )
        new_expiry: datetime | None | _UnsetType = _UNSET
        if expires_at is not _UNSET:
            new_expiry = (
                None if expires_at is None else ensure_utc(expires_at, field_name="expires_at")
            )
        timestamp = self._now(now)
        with self._lock:
            record = self._require_record(normalized_name)
            active = record.active_version
            if fields is not None and not isinstance(fields, Mapping):
                raise CredentialValidationError(
                    "Credential fields must be a mapping",
                    details={"field": "fields", "value_type": type(fields).__name__},
                )
            old_raw: str | None = None
            normalized_fields: dict[str, str] | None = None
            if fields is not None:
                old_raw, normalized_fields = self._merged_fields(record, active.version, fields)
            final_description = record.description if new_description is None else new_description
            final_expiry = active.expires_at if new_expiry is _UNSET else new_expiry
            if (
                fields is None
                and final_description == record.description
                and final_expiry == active.expires_at
            ):
                return record
            if normalized_fields is not None:
                self._write_vault_raw(
                    normalized_name,
                    active.version,
                    self._serialize(fields=normalized_fields),
                )
                new_active = replace(
                    active,
                    field_names=tuple(sorted(normalized_fields)),
                    expires_at=final_expiry,
                )
            else:
                new_active = replace(active, expires_at=final_expiry)
            updated = replace(
                record,
                description=final_description,
                updated_at=timestamp,
                versions=tuple(
                    new_active if item.version == active.version else item
                    for item in record.versions
                ),
            )
            try:
                revision = self._repo(
                    "save", updated, expected_version=record.revision, name=normalized_name
                )
            except BaseException:
                if old_raw is not None:
                    self._best_effort(
                        lambda: self._write_vault_raw(normalized_name, active.version, old_raw)
                    )
                raise
            stored = replace(updated, revision=revision)
        metadata = {} if fields is None else {"changed_fields": sorted(str(key) for key in fields)}
        self._emit_audit(
            CREDENTIAL_UPDATED_ACTION, stored, actor, request, timestamp, metadata
        )
        return stored

    update_credential = update

    def rotate(
        self,
        name: str,
        fields: Mapping[str, str] | None = None,
        *,
        expires_at: datetime | None | _UnsetType = _UNSET,
        grace_period: timedelta = DEFAULT_ROTATION_GRACE_PERIOD,
        actor_id: str = "system",
        request_id: str | None = None,
        now: datetime | None = None,
    ) -> CredentialRecord:
        """Create a new version while keeping the previous version briefly usable."""

        normalized_name = validate_credential_name(name)
        if fields is None or not isinstance(fields, Mapping):
            raise CredentialValidationError(
                "Rotation requires new credential fields as a mapping",
                details={"field": "fields", "reason": "required"},
            )
        if not isinstance(grace_period, timedelta) or not (
            timedelta(0) <= grace_period <= MAX_ROTATION_GRACE_PERIOD
        ):
            raise CredentialValidationError(
                "grace_period must be between 0 and 30 days",
                details={"field": "grace_period"},
            )
        actor = _validate_text(actor_id, field_name="actor_id", required=True)
        actor = actor.strip() if actor else ""
        request = _validate_text(request_id, field_name="request_id")
        new_expiry: datetime | None | _UnsetType = _UNSET
        if expires_at is not _UNSET:
            new_expiry = (
                None if expires_at is None else ensure_utc(expires_at, field_name="expires_at")
            )
        timestamp = self._now(now)
        with self._lock:
            record = self._require_record(normalized_name)
            active = record.active_version
            _old_raw, normalized_fields = self._merged_fields(record, active.version, fields)
            new_version_number = max(item.version for item in record.versions) + 1
            final_expiry = active.expires_at if new_expiry is _UNSET else new_expiry
            new_version = CredentialVersion(
                new_version_number,
                timestamp,
                tuple(sorted(normalized_fields)),
                final_expiry,
            )
            to_retire = tuple(
                item.version
                for item in record.versions
                if item.version != active.version and item.retired_at is None
            )
            versions = tuple(
                replace(item, retired_at=timestamp) if item.version in to_retire else item
                for item in record.versions
            ) + (new_version,)
            updated = replace(
                record,
                updated_at=timestamp,
                current_version=new_version_number,
                previous_version=active.version,
                rotation_grace_until=timestamp + grace_period,
                versions=versions,
            )
            self._write_vault_raw(
                normalized_name,
                new_version_number,
                self._serialize(fields=normalized_fields),
            )
            try:
                revision = self._repo(
                    "save", updated, expected_version=record.revision, name=normalized_name
                )
            except BaseException:
                self._best_effort(
                    lambda: self._delete_vault_key(normalized_name, new_version_number)
                )
                raise
            stored = replace(updated, revision=revision)
        self._emit_audit(
            CREDENTIAL_ROTATED_ACTION, stored, actor, request, timestamp,
            {
                "old_version": active.version,
                "new_version": new_version_number,
                "changed_fields": sorted(str(key) for key in fields),
                "rotation_grace_until": (
                    None if stored.rotation_grace_until is None
                    else stored.rotation_grace_until.isoformat()
                ),
            },
        )
        for version in to_retire:
            self._delete_vault_key(normalized_name, version)
        return stored

    rotate_key = rotate
    rotate_credential = rotate

    def complete_rotation(
        self,
        name: str,
        *,
        actor_id: str = "system",
        request_id: str | None = None,
        now: datetime | None = None,
    ) -> CredentialRecord:
        """Retire and delete the previous version, ending the dual-key window."""

        normalized_name = validate_credential_name(name)
        actor = _validate_text(actor_id, field_name="actor_id", required=True)
        actor = actor.strip() if actor else ""
        request = _validate_text(request_id, field_name="request_id")
        timestamp = self._now(now)
        with self._lock:
            record = self._require_record(normalized_name)
            if record.previous_version is None:
                return record
            retired_version = record.previous_version
            updated = replace(
                record,
                previous_version=None,
                rotation_grace_until=None,
                updated_at=timestamp,
                versions=tuple(
                    replace(item, retired_at=item.retired_at or timestamp)
                    if item.version == retired_version
                    else item
                    for item in record.versions
                ),
            )
            revision = self._repo(
                "save", updated, expected_version=record.revision, name=normalized_name
            )
            stored = replace(updated, revision=revision)
        self._emit_audit(
            CREDENTIAL_ROTATION_COMPLETED_ACTION, stored, actor, request, timestamp,
            {"retired_version": retired_version},
        )
        self._delete_vault_key(normalized_name, retired_version)
        return stored

    finish_rotation = complete_rotation
    finalize_rotation = complete_rotation

    def delete(
        self,
        name: str,
        *,
        actor_id: str = "system",
        request_id: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Delete metadata and every vault version idempotently."""

        normalized_name = validate_credential_name(name)
        actor = _validate_text(actor_id, field_name="actor_id", required=True)
        actor = actor.strip() if actor else ""
        request = _validate_text(request_id, field_name="request_id")
        timestamp = self._now(now)
        first_error: CredentialVaultError | None = None
        with self._lock:
            record = self._repo("get", normalized_name)
            if record is None:
                return False
            if not self._repo(
                "delete", normalized_name, expected_version=record.revision
            ):
                return False
            for item in record.versions:
                try:
                    self._delete_vault_key(normalized_name, item.version)
                except CredentialVaultError as exc:
                    first_error = first_error or exc
        self._emit_audit(
            CREDENTIAL_DELETED_ACTION, record, actor, request, timestamp,
            {"versions": [item.version for item in record.versions]},
        )
        if first_error is not None:
            raise first_error
        return True

    delete_credential = delete

    def resolve(
        self,
        name: str,
        *,
        version: int | None = None,
        now: datetime | None = None,
    ) -> ResolvedCredential:
        """Resolve one credential version; defaults to the active version."""

        normalized_name = validate_credential_name(name)
        if version is not None and (
            isinstance(version, bool) or not isinstance(version, int) or version < 1
        ):
            raise CredentialValidationError(
                "version must be a positive integer", details={"field": "version"}
            )
        current_time = self._now(now)
        with self._lock:
            record = self._require_record(normalized_name)
            version_number = record.current_version if version is None else version
            metadata = record.version_metadata(version_number)
            if metadata is None:
                raise CredentialVersionNotFoundError(normalized_name, version_number)
            if version_number != record.current_version:
                if (
                    metadata.retired_at is not None
                    or record.previous_version != version_number
                    or record.rotation_grace_until is None
                    or current_time >= record.rotation_grace_until
                ):
                    reason = (
                        "grace_expired"
                        if record.previous_version == version_number
                        and record.rotation_grace_until is not None
                        and current_time >= record.rotation_grace_until
                        else "retired"
                    )
                    raise CredentialVersionRetiredError(
                        normalized_name, version_number, reason=reason
                    )
            if metadata.expires_at is not None and current_time >= metadata.expires_at:
                raise CredentialExpiredError(
                    normalized_name, version_number, metadata.expires_at
                )
            raw = self._read_vault_raw(normalized_name, version_number)
            fields = self._decode_fields(record, version_number, raw)
            return ResolvedCredential(
                normalized_name, record.credential_type, version_number, fields
            )

    resolve_credential = resolve

    def resolve_dual_key(
        self,
        name: str,
        *,
        now: datetime | None = None,
    ) -> tuple[ResolvedCredential, ResolvedCredential]:
        """Return ``(current, previous)`` while the rotation window is active."""

        normalized_name = validate_credential_name(name)
        current_time = self._now(now)
        with self._lock:
            record = self._require_record(normalized_name)
            if record.previous_version is None or not record.rotation_active(current_time):
                raise CredentialVersionRetiredError(
                    normalized_name,
                    record.previous_version or record.current_version,
                    reason="rotation_not_active",
                )
            return (
                self.resolve(normalized_name, now=current_time),
                self.resolve(
                    normalized_name,
                    version=record.previous_version,
                    now=current_time,
                ),
            )

    resolve_transition = resolve_dual_key
    resolve_dual = resolve_dual_key

    def resolve_reference(
        self,
        reference: str,
        *,
        version: int | None = None,
        now: datetime | None = None,
    ) -> str:
        """Resolve a full ``{{credential:name.field}}`` reference to one value."""

        name, field_name = parse_credential_reference(reference)
        return self._resolve_field(name, field_name, version=version, now=self._now(now))

    resolve_credential_reference = resolve_reference

    def resolve_parameters(
        self,
        value: Any,
        *,
        version: int | None = None,
        now: datetime | None = None,
    ) -> Any:
        """Recursively resolve credential references in node parameters."""

        return self._resolve_value(value, version=version, now=self._now(now))

    resolve_references = resolve_parameters
    resolve_template = resolve_parameters

    def redact(self, value: Any, secrets: Iterable[str] = ()) -> Any:
        """Return a log-safe copy with references, keys, and secrets masked."""

        return redact_credential_values(value, secrets)

    redact_log = redact
    redact_parameters = redact

    def expiring(
        self,
        within: timedelta = DEFAULT_EXPIRY_WINDOW,
        *,
        now: datetime | None = None,
        include_expired: bool = False,
    ) -> list[CredentialRecord]:
        """Return credentials expiring inside the reminder window, soonest first."""

        if not isinstance(within, timedelta) or within < timedelta(0):
            raise CredentialValidationError(
                "within must be a non-negative timedelta", details={"field": "within"}
            )
        if not isinstance(include_expired, bool):
            raise CredentialValidationError(
                "include_expired must be a boolean", details={"field": "include_expired"}
            )
        current_time = self._now(now)
        cutoff = current_time + within
        selected: list[tuple[datetime, CredentialRecord]] = []
        for record in self._list_all_records():
            expires_at = record.expires_at
            if expires_at is None:
                continue
            if expires_at <= current_time:
                if include_expired:
                    selected.append((expires_at, record))
            elif expires_at <= cutoff:
                selected.append((expires_at, record))
        selected.sort(key=lambda item: (item[0], item[1].name))
        return [record for _, record in selected]

    expiring_soon = expiring
    list_expiring = expiring
    get_expiring = expiring

    def list_expired(self, *, now: datetime | None = None) -> list[CredentialRecord]:
        """Return credentials whose active version has already expired."""

        return self.expiring(timedelta(0), now=now, include_expired=True)

    expired = list_expired

    def _resolve_field(
        self, name: str, field_name: str, *, version: int | None, now: datetime
    ) -> str:
        resolved = self.resolve(name, version=version, now=now)
        if field_name not in resolved:
            raise CredentialResolutionError(
                reason="field_not_found", name=name, field=field_name
            )
        return resolved[field_name]

    def _resolve_value(self, value: Any, *, version: int | None, now: datetime) -> Any:
        if isinstance(value, str):
            return self._resolve_template(value, version=version, now=now)
        if isinstance(value, Mapping):
            return {
                key: self._resolve_value(item, version=version, now=now)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            resolved = [
                self._resolve_value(item, version=version, now=now) for item in value
            ]
            return tuple(resolved) if isinstance(value, tuple) else resolved
        return value

    def _resolve_template(self, template: str, *, version: int | None, now: datetime) -> str:
        matches = list(CREDENTIAL_TOKEN_PATTERN.finditer(template))
        if not matches:
            if "{{credential:" in template:
                raise CredentialResolutionError(reason="invalid_reference")
            return template
        if len(matches) == 1 and matches[0].span() == (0, len(template)):
            name, field_name = parse_credential_reference(matches[0].group(0))
            return self._resolve_field(name, field_name, version=version, now=now)
        chunks: list[str] = []
        cursor = 0
        for match in matches:
            literal = template[cursor : match.start()]
            if "{{credential:" in literal:
                raise CredentialResolutionError(reason="invalid_reference")
            chunks.append(literal)
            name, field_name = parse_credential_reference(match.group(0))
            chunks.append(self._resolve_field(name, field_name, version=version, now=now))
            cursor = match.end()
        tail = template[cursor:]
        if "{{credential:" in tail:
            raise CredentialResolutionError(reason="invalid_reference")
        chunks.append(tail)
        return "".join(chunks)

    def _merged_fields(
        self,
        record: CredentialRecord,
        version: int,
        changes: Mapping[str, str],
    ) -> tuple[str, dict[str, str]]:
        raw = self._read_vault_raw(record.name, version)
        merged = self._decode_fields(record, version, raw)
        merged.update(changes)
        return raw, validate_credential_fields(
            record.credential_type, merged, custom_schema=self._custom_schema
        )

    @staticmethod
    def _serialize(*, fields: Mapping[str, str]) -> str:
        try:
            return json.dumps(
                dict(fields), ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
        except (TypeError, ValueError):
            raise CredentialValidationError(
                "Credential fields could not be serialized", details={"field": "fields"}
            ) from None

    def _decode_fields(
        self, record: CredentialRecord, version: int, raw: str
    ) -> dict[str, str]:
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError):
            raise CredentialVaultError(
                reason="corrupt_secret_payload", name=record.name, version=version
            ) from None
        if not isinstance(decoded, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in decoded.items()
        ):
            raise CredentialVaultError(
                reason="corrupt_secret_payload", name=record.name, version=version
            )
        try:
            return validate_credential_fields(
                record.credential_type, decoded, custom_schema=self._custom_schema
            )
        except CredentialValidationError:
            raise CredentialVaultError(
                reason="invalid_secret_payload", name=record.name, version=version
            ) from None

    def _read_vault_raw(self, name: str, version: int) -> str:
        try:
            raw = self._vault.get(credential_vault_key(name, version))
        except Exception:
            raise CredentialVaultError(
                reason="secret_unavailable", name=name, version=version
            ) from None
        if not isinstance(raw, str):
            raise CredentialVaultError(
                reason="corrupt_secret_payload", name=name, version=version
            )
        return raw

    def _write_vault_raw(self, name: str, version: int, raw: str) -> None:
        setter = getattr(self._vault, "set", None)
        if not callable(setter):
            raise CredentialVaultError(
                reason="vault_not_writable", name=name, version=version
            )
        try:
            setter(credential_vault_key(name, version), raw)
        except Exception:
            raise CredentialVaultError(
                reason="vault_write_failed", name=name, version=version
            ) from None

    def _delete_vault_key(self, name: str, version: int) -> bool:
        deleter = getattr(self._vault, "delete", None)
        if not callable(deleter):
            raise CredentialVaultError(
                reason="vault_not_writable", name=name, version=version
            )
        try:
            return bool(deleter(credential_vault_key(name, version)))
        except Exception:
            raise CredentialVaultError(
                reason="vault_delete_failed", name=name, version=version
            ) from None

    @staticmethod
    def _best_effort(action: Callable[[], object]) -> None:
        try:
            action()
        except Exception:
            pass

    def _repo(self, operation: str, *args: Any, name: str | None = None, **kwargs: Any) -> Any:
        try:
            return getattr(self._repository, operation)(*args, **kwargs)
        except CredentialError:
            raise
        except Exception:
            raise CredentialRepositoryError(
                reason=f"{operation}_failed", name=name
            ) from None

    def _require_record(self, name: str) -> CredentialRecord:
        record = self._repo("get", name)
        if record is None:
            raise CredentialNotFoundError(name)
        return record

    def _list_all_records(self) -> list[CredentialRecord]:
        records: list[CredentialRecord] = []
        with self._lock:
            while True:
                page = self._repo(
                    "list", credential_type=None, limit=_PAGE_SIZE, offset=len(records)
                )
                records.extend(page)
                if len(page) < _PAGE_SIZE:
                    return records

    def _now(self, now: datetime | None) -> datetime:
        if now is not None:
            return ensure_utc(now, field_name="now")
        if self._clock is None:
            return datetime.now(timezone.utc)
        value = (
            self._clock.now()
            if callable(getattr(self._clock, "now", None))
            else self._clock()
        )
        return ensure_utc(value, field_name="now")

    def _emit_audit(
        self,
        action: str,
        record: CredentialRecord,
        actor_id: str,
        request_id: str | None,
        timestamp: datetime,
        extra: Mapping[str, Any],
    ) -> None:
        if self._audit_log is None:
            return
        metadata = {
            "credential_type": record.credential_type.value,
            "current_version": record.current_version,
            **extra,
        }
        try:
            self._audit_log.append(
                actor_id=actor_id,
                action=action,
                resource_type="credential",
                resource_id=record.name,
                outcome="success",
                request_id=request_id,
                metadata=metadata,
                occurred_at=timestamp,
            )
        except Exception:
            raise CredentialAuditError() from None

    def __repr__(self) -> str:
        return (
            f"CredentialService(vault={type(self._vault).__name__}, "
            f"repository={type(self._repository).__name__})"
        )


CredentialManager = CredentialService


def resolve_credential_references(
    value: Any,
    service: CredentialService,
    *,
    version: int | None = None,
    now: datetime | None = None,
) -> Any:
    """Resolve credential references in parameters using a credential service."""

    if not hasattr(service, "resolve_parameters"):
        raise CredentialValidationError(
            "service must expose resolve_parameters()", details={"field": "service"}
        )
    return service.resolve_parameters(value, version=version, now=now)


__all__ = [
    "CREDENTIAL_CREATED_ACTION",
    "CREDENTIAL_DELETED_ACTION",
    "CREDENTIAL_ROTATED_ACTION",
    "CREDENTIAL_ROTATION_COMPLETED_ACTION",
    "CREDENTIAL_UPDATED_ACTION",
    "DEFAULT_EXPIRY_WINDOW",
    "DEFAULT_ROTATION_GRACE_PERIOD",
    "MAX_ROTATION_GRACE_PERIOD",
    "MAX_VAULT_KEY_LENGTH",
    "VAULT_KEY_PREFIX",
    "CredentialAuditSink",
    "CredentialClock",
    "CredentialManager",
    "CredentialRepository",
    "CredentialService",
    "InMemoryCredentialRepository",
    "MutableSecretVault",
    "credential_vault_key",
    "resolve_credential_references",
]

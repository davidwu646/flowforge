"""Multipart upload manager layered over a storage backend."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from threading import RLock
from types import MappingProxyType
from typing import Any

from .backends import DEFAULT_CONTENT_TYPE, StorageBackend
from .errors import (
    ChecksumMismatchError,
    InvalidUploadPartError,
    StorageObjectNotFoundError,
    StorageSerializationError,
    StorageValidationError,
    UploadIncompleteError,
    UploadSessionExpiredError,
    UploadSessionNotFoundError,
)
from .models import (
    DEFAULT_PRESIGN_TTL_SECONDS,
    INTERNAL_PATH_PREFIX,
    MAX_OBJECT_SIZE,
    MAX_PARTS,
    MAX_PART_SIZE,
    MIN_PART_SIZE,
    ClockLike,
    ObjectMetadata,
    StorageClass,
    StorageKey,
    UploadPart,
    UploadSession,
    format_utc,
    normalize_sha256,
    normalize_utc,
    resolve_clock,
    sha256_hex,
    validate_content_type,
)

DEFAULT_SESSION_TTL_SECONDS = 86_400
MAX_SESSION_TTL_SECONDS = 7 * 86_400
_SESSION_INDEX_NAME = "_sessions.json"


class MultipartManager:
    """Coordinate resumable multipart uploads on top of any backend."""

    def __init__(
        self,
        backend: StorageBackend,
        *,
        clock: ClockLike | None = None,
        session_ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        if not isinstance(session_ttl_seconds, int) or isinstance(
            session_ttl_seconds, bool
        ):
            raise StorageValidationError("session_ttl_seconds must be an integer")
        if session_ttl_seconds < 1 or session_ttl_seconds > MAX_SESSION_TTL_SECONDS:
            raise StorageValidationError(
                "session_ttl_seconds out of bounds",
                details={"value": session_ttl_seconds, "max": MAX_SESSION_TTL_SECONDS},
            )
        if id_factory is not None and not callable(id_factory):
            raise StorageValidationError("id_factory must be callable")
        self._backend = backend
        self._clock = resolve_clock(clock)
        self._session_ttl_seconds = session_ttl_seconds
        self._id_factory = id_factory
        self._lock = RLock()
        self._sessions: dict[str, UploadSession] = {}
        self._counter = 0

    @property
    def backend(self) -> StorageBackend:
        """Return the underlying storage backend."""

        return self._backend

    def _now(self) -> datetime:
        return self._clock()

    def _new_id(self, key: StorageKey, now: datetime) -> str:
        if self._id_factory is not None:
            generated = self._id_factory()
            if not isinstance(generated, str) or not generated.strip():
                raise StorageValidationError("id_factory must return a non-empty string")
            return generated
        with self._lock:
            self._counter += 1
            sequence = self._counter
        seed = f"{key.key}:{format_utc(now)}:{sequence}"
        return f"up_{sha256_hex(seed.encode('utf-8'))[:24]}"

    def _part_key(self, session_id: str, part_number: int) -> StorageKey:
        return StorageKey.parse(
            f"tenants/_internal/{INTERNAL_PATH_PREFIX}/{session_id}/"
            f"parts/{part_number:05d}"
        )

    def _session_meta_key(self, session_id: str) -> StorageKey:
        return StorageKey.parse(
            f"tenants/_internal/{INTERNAL_PATH_PREFIX}/{session_id}/session.json"
        )

    def _session_index_key(self) -> StorageKey:
        return StorageKey.parse(
            f"tenants/_internal/{INTERNAL_PATH_PREFIX}/{_SESSION_INDEX_NAME}"
        )

    def _persist_session(self, session: UploadSession) -> None:
        serialized = json.dumps(
            session.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        self._backend.put(
            self._session_meta_key(session.id),
            serialized,
            content_type="application/json",
            storage_class=StorageClass.STANDARD,
            now=self._now(),
        )

    def _ensure_loaded(self, session_id: str) -> UploadSession | None:
        cached = self._sessions.get(session_id)
        if cached is not None:
            return cached
        try:
            raw = self._backend.get(self._session_meta_key(session_id))
        except StorageObjectNotFoundError:
            return None
        try:
            decoded = json.loads(raw.decode("utf-8"))
            session = UploadSession.from_dict(decoded)
        except (UnicodeDecodeError, json.JSONDecodeError, StorageSerializationError) as exc:
            raise StorageSerializationError(
                f"Corrupt upload session metadata for {session_id!r}",
                details={"session_id": session_id},
            ) from exc
        self._sessions[session.id] = session
        return session

    def _require_session(self, session_id: str) -> UploadSession:
        if not isinstance(session_id, str) or not session_id:
            raise StorageValidationError("session_id must be a non-empty string")
        with self._lock:
            session = self._ensure_loaded(session_id)
            if session is None:
                raise UploadSessionNotFoundError(session_id)
            return session

    def _check_expiry(self, session: UploadSession, now: datetime) -> None:
        if session.is_expired(now):
            assert session.expires_at is not None
            raise UploadSessionExpiredError(
                session.id, expires_at=format_utc(session.expires_at)
            )

    def initiate(
        self,
        key: StorageKey,
        *,
        total_size: int,
        part_size: int | None = None,
        content_type: str = DEFAULT_CONTENT_TYPE,
        custom_metadata: Mapping[str, str] | None = None,
        session_ttl_seconds: int | None = None,
        session_id: str | None = None,
    ) -> UploadSession:
        """Create a new upload session after validating size bounds."""

        if not isinstance(key, StorageKey):
            raise StorageValidationError("key must be a StorageKey")
        if isinstance(total_size, bool) or not isinstance(total_size, int):
            raise StorageValidationError("total_size must be an integer")
        if total_size < 0 or total_size > MAX_OBJECT_SIZE:
            raise StorageValidationError(
                "total_size out of bounds",
                details={"total_size": total_size, "max": MAX_OBJECT_SIZE},
            )
        if part_size is None:
            part_size = max(MIN_PART_SIZE, min(total_size or MIN_PART_SIZE, MAX_PART_SIZE))
            if total_size > 0:
                # Round up so the session never needs more than MAX_PARTS parts.
                minimum_for_parts = (
                    total_size + MAX_PARTS - 1
                ) // MAX_PARTS
                part_size = max(part_size, minimum_for_parts)
        if isinstance(part_size, bool) or not isinstance(part_size, int):
            raise StorageValidationError("part_size must be an integer")
        if part_size < MIN_PART_SIZE or part_size > MAX_PART_SIZE:
            raise StorageValidationError(
                "part_size out of bounds",
                details={
                    "part_size": part_size,
                    "min": MIN_PART_SIZE,
                    "max": MAX_PART_SIZE,
                },
            )
        if total_size == 0:
            part_size = MIN_PART_SIZE
        ttl = (
            self._session_ttl_seconds
            if session_ttl_seconds is None
            else session_ttl_seconds
        )
        if isinstance(ttl, bool) or not isinstance(ttl, int):
            raise StorageValidationError("session_ttl_seconds must be an integer")
        if ttl < 1 or ttl > MAX_SESSION_TTL_SECONDS:
            raise StorageValidationError(
                "session_ttl_seconds out of bounds",
                details={"value": ttl, "max": MAX_SESSION_TTL_SECONDS},
            )
        validate_content_type(content_type)
        now = self._now()
        resolved_id = session_id if session_id is not None else self._new_id(key, now)
        session = UploadSession(
            id=resolved_id,
            key=key,
            total_size=total_size,
            part_size=part_size,
            created_at=now,
            expires_at=now + timedelta(seconds=ttl),
            parts=MappingProxyType({}),
        )
        with self._lock:
            if resolved_id in self._sessions:
                raise StorageValidationError(
                    "upload session id already exists",
                    details={"session_id": resolved_id},
                )
            try:
                self._backend.head(self._session_meta_key(resolved_id))
            except StorageObjectNotFoundError:
                pass
            else:
                raise StorageValidationError(
                    "upload session id already exists",
                    details={"session_id": resolved_id},
                )
            self._persist_session(session)
            self._sessions[resolved_id] = session
        return session

    def _expected_part_size(self, session: UploadSession, part_number: int) -> int:
        if part_number < 1 or part_number > session.expected_part_count:
            raise InvalidUploadPartError(
                f"Part number {part_number} is outside 1..{session.expected_part_count}",
                session_id=session.id,
                part_number=part_number,
                reason="part_number_out_of_bounds",
                details={"expected_parts": session.expected_part_count},
            )
        if part_number < session.expected_part_count:
            return session.part_size
        remaining = session.total_size - session.part_size * (
            session.expected_part_count - 1
        )
        return remaining

    def upload_part(
        self,
        session_id: str,
        part_number: int,
        data: bytes,
        *,
        sha256: str | None = None,
    ) -> UploadPart:
        """Upload one part, enforcing size rules and optional SHA-256 verification."""

        if isinstance(part_number, bool) or not isinstance(part_number, int):
            raise StorageValidationError("part_number must be an integer")
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise StorageValidationError(
                "part data must be bytes-like",
                details={"value_type": type(data).__name__},
            )
        payload = bytes(data)
        expected_digest = (
            normalize_sha256(sha256, field_name="part sha256")
            if sha256 is not None
            else None
        )
        with self._lock:
            session = self._require_session(session_id)
            now = self._now()
            self._check_expiry(session, now)
            expected_size = self._expected_part_size(session, part_number)
            if len(payload) != expected_size:
                raise InvalidUploadPartError(
                    f"Part {part_number} has size {len(payload)}, expected {expected_size}",
                    session_id=session.id,
                    part_number=part_number,
                    reason="size_mismatch",
                    details={
                        "actual_size": len(payload),
                        "expected_size": expected_size,
                    },
                )
            actual_digest = sha256_hex(payload)
            if expected_digest is not None and actual_digest != expected_digest:
                raise ChecksumMismatchError(
                    f"{session.key.key}#part-{part_number}",
                    expected=expected_digest,
                    actual=actual_digest,
                )
            self._backend.put(
                self._part_key(session.id, part_number),
                payload,
                content_type="application/octet-stream",
                custom_metadata={"session_id": session.id, "part_number": str(part_number)},
                storage_class=StorageClass.STANDARD,
                now=now,
            )
            part = UploadPart(size=len(payload), sha256=actual_digest)
            updated = session.with_part(part_number, part)
            self._persist_session(updated)
            self._sessions[session.id] = updated
            return part

    def list_parts(self, session_id: str) -> dict[int, UploadPart]:
        """Return received parts keyed by part number."""

        with self._lock:
            session = self._require_session(session_id)
            return dict(session.parts)

    def get_session(self, session_id: str) -> UploadSession:
        """Return the current session snapshot."""

        with self._lock:
            return self._require_session(session_id)

    def correct_part(
        self,
        session_id: str,
        part_number: int,
        data: bytes,
        *,
        sha256: str | None = None,
    ) -> UploadPart:
        """Re-upload an existing part for a session."""

        return self.upload_part(session_id, part_number, data, sha256=sha256)

    def complete(
        self,
        session_id: str,
        *,
        sha256: str | None = None,
        content_type: str | None = None,
    ) -> ObjectMetadata:
        """Assemble all parts in order into the final object."""

        expected_overall = (
            normalize_sha256(sha256, field_name="sha256")
            if sha256 is not None
            else None
        )
        with self._lock:
            session = self._require_session(session_id)
            now = self._now()
            self._check_expiry(session, now)
            expected_count = session.expected_part_count
            missing = tuple(
                number
                for number in range(1, expected_count + 1)
                if number not in session.parts
            )
            if missing:
                raise UploadIncompleteError(
                    session.id,
                    reason="missing_parts",
                    missing_parts=missing,
                    expected_size=session.total_size,
                    actual_size=session.received_bytes,
                )
            chunks: list[bytes] = []
            for number in range(1, expected_count + 1):
                part_key = self._part_key(session.id, number)
                try:
                    chunk = self._backend.get(part_key)
                except StorageObjectNotFoundError as exc:
                    raise UploadIncompleteError(
                        session.id,
                        reason="part_payload_missing",
                        missing_parts=(number,),
                    ) from exc
                recorded = session.parts[number]
                actual_digest = sha256_hex(chunk)
                if len(chunk) != recorded.size or actual_digest != recorded.sha256:
                    raise ChecksumMismatchError(
                        part_key.key,
                        expected=recorded.sha256,
                        actual=actual_digest,
                    )
                chunks.append(chunk)
            assembled = b"".join(chunks)
            if len(assembled) != session.total_size:
                raise UploadIncompleteError(
                    session.id,
                    reason="total_size_mismatch",
                    expected_size=session.total_size,
                    actual_size=len(assembled),
                )
            overall = sha256_hex(assembled)
            if expected_overall is not None and overall != expected_overall:
                raise ChecksumMismatchError(
                    session.key.key, expected=expected_overall, actual=overall
                )
            metadata = self._backend.put(
                session.key,
                assembled,
                content_type=content_type or DEFAULT_CONTENT_TYPE,
                storage_class=StorageClass.STANDARD,
                now=now,
            )
            self._cleanup_parts(session.id, expected_count)
            self._sessions.pop(session.id, None)
            return metadata

    def _cleanup_parts(self, session_id: str, expected_count: int) -> None:
        for number in range(1, expected_count + 1):
            self._backend.delete(self._part_key(session_id, number))
        self._backend.delete(self._session_meta_key(session_id))

    def abort(self, session_id: str) -> bool:
        """Abort a session and delete all stored parts."""

        with self._lock:
            session = self._require_session(session_id)
            self._cleanup_parts(session.id, session.expected_part_count)
            self._sessions.pop(session.id, None)
            return True

    def expire_stale(self, now: datetime | None = None) -> list[str]:
        """Expire sessions whose deadline has passed and return their IDs."""

        timestamp = self._now() if now is None else normalize_utc(now, field_name="now")
        expired: list[str] = []
        with self._lock:
            candidates = dict(self._sessions)
            # Also discover persisted sessions not yet cached.
            for metadata in self._backend.list(
                tenant="_internal", prefix=f"tenants/_internal/{INTERNAL_PATH_PREFIX}/"
            ):
                if not metadata.key.path.endswith("/session.json"):
                    continue
                raw_id = metadata.key.path.split("/")[-2]
                if raw_id not in candidates:
                    loaded = self._ensure_loaded(raw_id)
                    if loaded is not None:
                        candidates[loaded.id] = loaded
            for session in sorted(candidates.values(), key=lambda item: item.id):
                if not session.is_expired(timestamp):
                    continue
                self._cleanup_parts(session.id, session.expected_part_count)
                self._sessions.pop(session.id, None)
                expired.append(session.id)
        return expired


__all__ = [
    "DEFAULT_SESSION_TTL_SECONDS",
    "MAX_SESSION_TTL_SECONDS",
    "MultipartManager",
]

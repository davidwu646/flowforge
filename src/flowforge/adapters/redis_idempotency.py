"""Distributed Redis idempotency-key storage backed by Lua transitions."""

from __future__ import annotations

import json
import math
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .errors import RedisIdempotencyError, RedisValidationError
from .redis_client import RedisClient, RedisNamespace, validate_key_segment

DEFAULT_IDEMPOTENCY_TTL_SECONDS = 86_400.0
MAX_FINGERPRINT_LENGTH = 512

Clock = Callable[[], float]

IDEMPOTENCY_CLAIM_SCRIPT = """-- flowforge:idempotency:claim:v1
local raw = redis.call('get', KEYS[1])
if not raw then
    redis.call('set', KEYS[1], ARGV[3], 'PX', ARGV[4])
    return {1, ARGV[3], ARGV[5]}
end
local ok, record = pcall(cjson.decode, raw)
if not ok then
    return {4, raw, ARGV[5]}
end
if record.fingerprint ~= ARGV[1] then
    return {4, raw, ARGV[5]}
end
if record.state == 'completed' then
    return {3, raw, ARGV[5]}
end
if record.state == 'in_progress' and tonumber(record.expires_at or 0) > tonumber(ARGV[5]) then
    return {2, raw, ARGV[5]}
end
redis.call('set', KEYS[1], ARGV[3], 'PX', ARGV[4])
return {1, ARGV[3], ARGV[5]}
"""

IDEMPOTENCY_COMPLETE_SCRIPT = """-- flowforge:idempotency:complete:v1
local raw = redis.call('get', KEYS[1])
if not raw then
    return {0, '', ARGV[4]}
end
local ok, record = pcall(cjson.decode, raw)
if not ok then
    return {4, raw, ARGV[4]}
end
if record.state == 'completed' then
    return {3, raw, ARGV[4]}
end
if record.state ~= 'in_progress' then
    return {4, raw, ARGV[4]}
end
if record.lease ~= ARGV[1] then
    return {2, raw, ARGV[4]}
end
record.state = 'completed'
record.lease = ''
record.status = tonumber(ARGV[5])
record.body = cjson.decode(ARGV[2])
record.updated_at = tonumber(ARGV[4])
record.expires_at = tonumber(ARGV[6])
local encoded = cjson.encode(record)
redis.call('set', KEYS[1], encoded, 'PX', ARGV[3])
return {1, encoded, ARGV[4]}
"""

IDEMPOTENCY_FAIL_SCRIPT = """-- flowforge:idempotency:fail:v1
local raw = redis.call('get', KEYS[1])
if not raw then
    return {0, '', ARGV[2]}
end
local ok, record = pcall(cjson.decode, raw)
if not ok then
    return {4, raw, ARGV[2]}
end
if record.state == 'completed' then
    return {3, raw, ARGV[2]}
end
if record.state ~= 'in_progress' then
    return {4, raw, ARGV[2]}
end
if record.lease ~= ARGV[1] then
    return {2, raw, ARGV[2]}
end
redis.call('del', KEYS[1])
return {1, '', ARGV[2]}
"""


class IdempotencyState(StrEnum):
    """State of a distributed idempotency record."""

    NEW = "new"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CONFLICT = "conflict"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class IdempotencyResult:
    """State-machine result returned by claim/complete/fail operations."""

    state: IdempotencyState
    lease: str | None = None
    status: int | None = None
    body: Any = None
    expires_at: float | None = None
    retry_after_seconds: float | None = None

    @property
    def response_status(self) -> int | None:
        return self.status

    @property
    def response_body(self) -> Any:
        return self.body


def _positive_float(value: object, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RedisValidationError(
            f"{field_name} must be a positive number",
            details={"field": field_name, "value": repr(value)},
        )
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise RedisValidationError(
            f"{field_name} must be a positive finite number",
            details={"field": field_name, "value": repr(value)},
        )
    return result


def _text(value: object, *, field_name: str, max_length: int | None = None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RedisValidationError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name, "value": repr(value)},
        )
    normalized = value.strip()
    if max_length is not None and len(normalized) > max_length:
        raise RedisValidationError(
            f"{field_name} must be at most {max_length} characters",
            details={"field": field_name, "length": len(normalized)},
        )
    return normalized


def _decode(raw: Any) -> dict[str, Any] | None:
    if raw in (None, "", b""):
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise RedisIdempotencyError(
            "stored idempotency record is not valid JSON",
            details={"raw_type": type(raw).__name__},
        ) from exc
    if not isinstance(parsed, dict):
        raise RedisIdempotencyError("stored idempotency record must be an object")
    return parsed


def _as_result(code: int, raw: Any, *, operation: str) -> tuple[int, dict[str, Any] | None]:
    record = _decode(raw)
    if code == 0 or (operation == "fail" and code == 1):
        return code, record
    if record is None:
        raise RedisIdempotencyError(
            f"idempotency {operation} returned an empty record",
            details={"operation": operation, "code": code},
        )
    return code, record


class RedisIdempotencyStore:
    """Redis idempotency store with lease ownership and result replay."""

    def __init__(
        self,
        client: RedisClient,
        *,
        namespace: str | RedisNamespace = "flowforge",
        domain: str = "idempotency",
        ttl_seconds: float = DEFAULT_IDEMPOTENCY_TTL_SECONDS,
        clock: Clock | None = None,
    ) -> None:
        if client is None:
            raise RedisValidationError("client must not be None")
        self._client = client
        self._namespace = (
            namespace if isinstance(namespace, RedisNamespace) else RedisNamespace(namespace)
        )
        self._domain = validate_key_segment(domain, field_name="domain")
        self.ttl_seconds = _positive_float(ttl_seconds, field_name="ttl_seconds")
        if clock is not None and not callable(clock):
            raise RedisValidationError("clock must be callable or None")
        self._clock: Clock = time.time if clock is None else clock

    def _scope_and_key(self, scope: str, key: str) -> tuple[str, str, str]:
        normalized_scope = validate_key_segment(scope, field_name="scope")
        normalized_key = validate_key_segment(key, field_name="key")
        identifier = f"{len(normalized_scope)}.{normalized_scope}.{normalized_key}"
        return normalized_scope, normalized_key, self._namespace.key(self._domain, identifier)

    def _now(self) -> float:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RedisValidationError("clock must return a number")
        result = float(value)
        if not math.isfinite(result):
            raise RedisValidationError("clock must return a finite number")
        return result

    def _ttl_ms(self, ttl_seconds: float | None) -> int:
        ttl = self.ttl_seconds if ttl_seconds is None else _positive_float(
            ttl_seconds, field_name="ttl_seconds"
        )
        return max(1, math.ceil(ttl * 1000))

    @staticmethod
    def _encode_record(record: Mapping[str, Any]) -> str:
        try:
            return json.dumps(
                dict(record),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise RedisIdempotencyError(
                "idempotency record must be JSON-serializable",
                details={"value_type": type(record).__name__},
            ) from exc

    @staticmethod
    def _validate_status(status: object) -> int:
        if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
            raise RedisValidationError(
                "status must be an HTTP status integer between 100 and 599",
                details={"field": "status", "value": repr(status)},
            )
        return status

    @staticmethod
    def _body_json(body: Any) -> str:
        try:
            return json.dumps(
                body,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise RedisIdempotencyError(
                "body must be JSON-serializable with finite numbers",
                details={"field": "body", "value_type": type(body).__name__},
            ) from exc

    @staticmethod
    def _from_record(
        record: Mapping[str, Any],
        *,
        state_override: IdempotencyState | None = None,
        include_lease: bool = False,
        now: float | None = None,
    ) -> IdempotencyResult:
        raw_state = str(record.get("state", "in_progress"))
        try:
            state = IdempotencyState(raw_state)
        except ValueError:
            state = IdempotencyState.IN_PROGRESS
        if state_override is not None:
            state = state_override
        expires_at = record.get("expires_at")
        retry_after = None
        if state is IdempotencyState.IN_PROGRESS and isinstance(expires_at, (int, float)):
            effective_now = time.time() if now is None else now
            retry_after = max(0.0, float(expires_at) - float(effective_now))
        status = record.get("status")
        if isinstance(status, bytes):
            status = status.decode("ascii")
        if status is not None:
            try:
                status = int(status)
            except (TypeError, ValueError):
                status = None
        return IdempotencyResult(
            state=state,
            lease=(str(record.get("lease") or "") or None) if include_lease else None,
            status=status,
            body=record.get("body"),
            expires_at=float(expires_at) if isinstance(expires_at, (int, float)) else None,
            retry_after_seconds=retry_after,
        )

    def claim(
        self,
        scope: str,
        key: str,
        request_fingerprint: str,
        *,
        ttl_seconds: float | None = None,
    ) -> IdempotencyResult:
        """Claim a key or return its existing state on duplicate/conflict."""

        _, _, storage_key = self._scope_and_key(scope, key)
        fingerprint = _text(
            request_fingerprint,
            field_name="request_fingerprint",
            max_length=MAX_FINGERPRINT_LENGTH,
        )
        ttl_ms = self._ttl_ms(ttl_seconds)
        lease = uuid.uuid4().hex
        now = self._now()
        record = {
            "state": IdempotencyState.IN_PROGRESS.value,
            "fingerprint": fingerprint,
            "lease": lease,
            "status": None,
            "body": None,
            "error": None,
            "created_at": now,
            "updated_at": now,
            "expires_at": now + ttl_ms / 1000.0,
        }
        raw = self._client.eval(
            IDEMPOTENCY_CLAIM_SCRIPT,
            1,
            storage_key,
            fingerprint,
            lease,
            self._encode_record(record),
            ttl_ms,
            now,
        )
        code, stored, now = self._as_transition(raw, operation="claim")
        if code == 1:
            return IdempotencyResult(
                state=IdempotencyState.NEW,
                lease=lease,
                expires_at=float(record["expires_at"]),
                retry_after_seconds=ttl_ms / 1000.0,
            )
        assert stored is not None
        if code == 2:
            return self._from_record(
                stored,
                state_override=IdempotencyState.IN_PROGRESS,
                now=now,
            )
        if code == 3:
            return self._from_record(stored, state_override=IdempotencyState.COMPLETED, now=now)
        return self._from_record(stored, state_override=IdempotencyState.CONFLICT, now=now)

    begin = claim

    @staticmethod
    def _as_transition(
        raw: Any,
        *,
        operation: str,
    ) -> tuple[int, dict[str, Any] | None, float]:
        if not isinstance(raw, (list, tuple)) or len(raw) < 3:
            raise RedisIdempotencyError(
                f"idempotency {operation} returned an unexpected result",
                details={"operation": operation, "result": repr(raw)},
            )
        code_raw, payload = raw[0], raw[1]
        if isinstance(code_raw, bytes):
            code_raw = code_raw.decode("ascii")
        try:
            code = int(code_raw)
        except (TypeError, ValueError) as exc:
            raise RedisIdempotencyError(
                f"idempotency {operation} returned an invalid code",
                details={"operation": operation, "code": repr(code_raw)},
            ) from exc
        now_raw = raw[2]
        if isinstance(now_raw, bytes):
            now_raw = now_raw.decode("ascii")
        try:
            resolved_now = float(now_raw)
        except (TypeError, ValueError) as exc:
            raise RedisIdempotencyError(
                f"idempotency {operation} returned an invalid timestamp",
                details={"operation": operation, "value": repr(now_raw)},
            ) from exc
        code, record = _as_result(code, payload, operation=operation)
        return code, record, resolved_now

    def complete(
        self,
        scope: str,
        key: str,
        lease: str,
        status: int,
        body: Any = None,
        *,
        ttl_seconds: float | None = None,
    ) -> IdempotencyResult:
        """Store a completed response for the current lease-holder."""

        _, _, storage_key = self._scope_and_key(scope, key)
        normalized_lease = _text(lease, field_name="lease")
        normalized_status = self._validate_status(status)
        ttl_ms = self._ttl_ms(ttl_seconds)
        now = self._now()
        encoded_body = self._body_json(body)
        raw = self._client.eval(
            IDEMPOTENCY_COMPLETE_SCRIPT,
            1,
            storage_key,
            normalized_lease,
            encoded_body,
            ttl_ms,
            now,
            normalized_status,
            now + ttl_ms / 1000.0,
        )
        code, stored, now = self._as_transition(raw, operation="complete")
        if code == 0:
            raise RedisIdempotencyError(
                "idempotency record is missing or expired",
                details={"operation": "complete", "state": "not_found"},
            )
        if code == 2:
            raise RedisIdempotencyError(
                "idempotency lease does not match the active record",
                details={"operation": "complete", "state": "lease_mismatch"},
            )
        assert stored is not None
        if code == 3:
            return self._from_record(stored, state_override=IdempotencyState.COMPLETED, now=now)
        if code != 1:
            raise RedisIdempotencyError(
                "idempotency complete encountered an invalid state",
                details={"operation": "complete", "code": code},
            )
        return self._from_record(stored, state_override=IdempotencyState.COMPLETED, now=now)

    def fail(self, scope: str, key: str, lease: str) -> IdempotencyResult:
        """Release an in-progress record; completed records are preserved."""

        _, _, storage_key = self._scope_and_key(scope, key)
        normalized_lease = _text(lease, field_name="lease")
        now = self._now()
        raw = self._client.eval(
            IDEMPOTENCY_FAIL_SCRIPT,
            1,
            storage_key,
            normalized_lease,
            now,
        )
        code, stored, now = self._as_transition(raw, operation="fail")
        if code == 1:
            return IdempotencyResult(state=IdempotencyState.FAILED)
        if code == 0:
            return IdempotencyResult(state=IdempotencyState.FAILED)
        if code == 2:
            raise RedisIdempotencyError(
                "idempotency lease does not match the active record",
                details={"operation": "fail", "state": "lease_mismatch"},
            )
        assert stored is not None
        if code == 3:
            return self._from_record(stored, state_override=IdempotencyState.COMPLETED, now=now)
        raise RedisIdempotencyError(
            "idempotency fail encountered an invalid state",
            details={"operation": "fail", "code": code},
        )

    release = fail

    def get(self, scope: str, key: str) -> IdempotencyResult | None:
        """Read the current record without changing it."""

        _, _, storage_key = self._scope_and_key(scope, key)
        record = _decode(self._client.get(storage_key))
        if record is None:
            return None
        return self._from_record(record, now=self._now())

    def delete(self, scope: str, key: str) -> int:
        """Delete a record unconditionally (administrative helper)."""

        _, _, storage_key = self._scope_and_key(scope, key)
        return int(self._client.delete(storage_key) or 0)


RedisIdempotency = RedisIdempotencyStore


__all__ = [
    "DEFAULT_IDEMPOTENCY_TTL_SECONDS",
    "IDEMPOTENCY_CLAIM_SCRIPT",
    "IDEMPOTENCY_COMPLETE_SCRIPT",
    "IDEMPOTENCY_FAIL_SCRIPT",
    "IdempotencyResult",
    "IdempotencyState",
    "MAX_FINGERPRINT_LENGTH",
    "RedisIdempotency",
    "RedisIdempotencyStore",
]

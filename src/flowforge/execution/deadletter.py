"""Dead-letter storage, poison detection, and safe replay planning.

The module builds on :mod:`flowforge.execution.envelope` and
:mod:`flowforge.execution.serialization` to capture failed attempts as
immutable :class:`DeadLetterEntry` snapshots. It provides:

* deterministic error fingerprinting that strips volatile IDs, numbers, and
  paths from error messages;
* a thread-safe :class:`InMemoryDeadLetterStore` with filtering, pagination,
  purging, and per-error-type statistics;
* :class:`PoisonDetector` for repeated-identical and cross-task crash-loop
  signatures;
* :class:`ReplayPlanner` for bounded, rate-spaced, dry-run-capable replay with
  explicit attempt/fencing/idempotency options; and
* :class:`ReplayExecutor` for applying a plan through an injected enqueue
  callable while recording per-entry outcomes and partial failures.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any, Final, Protocol, TypeAlias, TypeVar, runtime_checkable

from ..domain.errors import FlowForgeError
from .envelope import MAX_IDENTIFIER_LENGTH, TaskEnvelope, make_idempotency_key
from .errors import ExecutionValidationError
from .results import (
    MAX_ERROR_MESSAGE_LENGTH,
    MAX_ERROR_TYPE_LENGTH,
    MAX_PAGE_LIMIT,
)
from .serialization import envelope_to_dict

T = TypeVar("T")

Duration: TypeAlias = float | int | timedelta
ReplayEnqueue: TypeAlias = Callable[[dict[str, Any]], object]

DEFAULT_POISON_SCORE_THRESHOLD: Final[float] = 0.7
_EPOCH: Final[datetime] = datetime(1970, 1, 1, tzinfo=timezone.utc)

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_URL_RE = re.compile(r"\bhttps?://[^\s<>'\"]+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_WINDOWS_PATH_RE = re.compile(
    r"(?<![\w])(?:[A-Za-z]:\\|\\\\)[^\s,;:'\"()\[\]{}<>]+"
)
_UNIX_PATH_RE = re.compile(r"(?<![\w:])(?:/[\w.@+-]+)+/?")
_PREFIXED_ID_RE = re.compile(
    r"\b(id|uid|uuid|task|run|node|job|req|request|trace|span|worker|attempt|"
    r"exec|execution|workflow|wf|tenant|entry)([-_:=/])([A-Za-z0-9_-]*\d[A-Za-z0-9_-]*)\b",
    re.IGNORECASE,
)
_HEX_ID_RE = re.compile(r"\b(?:0x)?[0-9a-fA-F]{8,}\b")
_NUMBER_RE = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class DeadLetterStoreStats:
    """Immutable snapshot of in-memory dead-letter store statistics."""

    total: int = 0
    total_failures: int = 0
    by_error_type: dict[str, int] = field(default_factory=dict)
    by_fingerprint: dict[str, int] = field(default_factory=dict)
    poison_entries: int = 0
    oldest_failed_at: datetime | None = None
    newest_failed_at: datetime | None = None
    puts: int = 0
    deletes: int = 0
    purges: int = 0
    get_hits: int = 0
    get_misses: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "total": self.total,
            "total_failures": self.total_failures,
            "by_error_type": dict(self.by_error_type),
            "by_fingerprint": dict(self.by_fingerprint),
            "poison_entries": self.poison_entries,
            "oldest_failed_at": _format_datetime(self.oldest_failed_at),
            "newest_failed_at": _format_datetime(self.newest_failed_at),
            "puts": self.puts,
            "deletes": self.deletes,
            "purges": self.purges,
            "get_hits": self.get_hits,
            "get_misses": self.get_misses,
        }


def _validate_text(
    value: object,
    *,
    field_name: str,
    max_length: int = MAX_IDENTIFIER_LENGTH,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise ExecutionValidationError(
            f"{field_name} must be a string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if not allow_empty and not value.strip():
        raise ExecutionValidationError(
            f"{field_name} must be non-empty",
            details={"field": field_name},
        )
    if len(value) > max_length:
        raise ExecutionValidationError(
            f"{field_name} must not exceed {max_length} characters",
            details={"field": field_name, "length": len(value), "max_length": max_length},
        )
    if "\x00" in value or "\r" in value or "\n" in value:
        raise ExecutionValidationError(
            f"{field_name} must not contain control characters",
            details={"field": field_name},
        )
    return value


def _validate_optional_text(
    value: object,
    *,
    field_name: str,
    max_length: int = MAX_IDENTIFIER_LENGTH,
) -> str | None:
    if value is None:
        return None
    return _validate_text(value, field_name=field_name, max_length=max_length)


def _normalize_datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ExecutionValidationError(
            f"{field_name} must be a timezone-aware datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value.astimezone(timezone.utc)


def _format_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_datetime(value: object, *, field_name: str) -> datetime:
    if isinstance(value, datetime):
        return _normalize_datetime(value, field_name=field_name)
    if not isinstance(value, str) or not value.strip():
        raise ExecutionValidationError(
            f"{field_name} must be an ISO-8601 timestamp string or datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ExecutionValidationError(
            f"{field_name} is not a valid ISO-8601 timestamp",
            details={"field": field_name, "value": value},
        ) from exc
    return _normalize_datetime(parsed, field_name=field_name)


def _coerce_finite_float(
    value: object,
    *,
    field_name: str,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExecutionValidationError(
            f"{field_name} must be a finite number",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    number = float(value)
    if not math.isfinite(number):
        raise ExecutionValidationError(
            f"{field_name} must be finite",
            details={"field": field_name},
        )
    if minimum is not None and number < minimum:
        raise ExecutionValidationError(
            f"{field_name} must be at least {minimum}",
            details={"field": field_name, "value": number, "minimum": minimum},
        )
    if maximum is not None and number > maximum:
        raise ExecutionValidationError(
            f"{field_name} must be at most {maximum}",
            details={"field": field_name, "value": number, "maximum": maximum},
        )
    return number


def _coerce_positive_int(value: object, *, field_name: str, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ExecutionValidationError(
            f"{field_name} must be an integer >= {minimum}",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _resolve_datetime_clock(clock: object | None) -> Callable[[], datetime]:
    if clock is None:
        return lambda: datetime.now(timezone.utc)
    if hasattr(clock, "now") and callable(getattr(clock, "now")):
        raw = clock.now  # type: ignore[union-attr]
    elif callable(clock):
        raw = clock
    else:
        raise ExecutionValidationError(
            "clock must provide now() or be callable",
            details={"value_type": type(clock).__name__},
        )

    def read() -> datetime:
        return _normalize_datetime(raw(), field_name="clock")

    return read


def _clone_json_object(value: object, *, field_name: str) -> dict[str, Any]:
    if isinstance(value, Mapping):
        raw: object = dict(value)
    else:
        raw = value
    try:
        encoded = json.dumps(raw, ensure_ascii=False, allow_nan=False, sort_keys=True)
        decoded = json.loads(encoded)
    except (TypeError, ValueError) as exc:
        raise ExecutionValidationError(
            f"{field_name} must be JSON-compatible",
            details={"field": field_name, "value_type": type(value).__name__},
        ) from exc
    if not isinstance(decoded, dict):
        raise ExecutionValidationError(
            f"{field_name} must be a JSON object",
            details={"field": field_name},
        )
    return decoded


def _has_control_characters(value: str) -> bool:
    return "\x00" in value or "\r" in value or "\n" in value


def normalize_error_message(message: str) -> str:
    """Normalize an error message for stable fingerprinting.

    Volatile identifiers (UUIDs, hex tokens, prefixed task/run/worker IDs),
    email addresses, URLs, filesystem paths, and numbers are replaced with
    stable placeholders. Whitespace is collapsed and text is lowercased.
    """

    if not isinstance(message, str):
        raise ExecutionValidationError(
            "message must be a string",
            details={"value_type": type(message).__name__},
        )
    text = message.strip()
    if not text:
        return ""
    text = _URL_RE.sub("<url>", text)
    text = _UUID_RE.sub("<id>", text)
    text = _EMAIL_RE.sub("<email>", text)
    text = _WINDOWS_PATH_RE.sub("<path>", text)
    text = _UNIX_PATH_RE.sub("<path>", text)
    text = _PREFIXED_ID_RE.sub(lambda match: f"{match.group(1)}{match.group(2)}<id>", text)
    text = _HEX_ID_RE.sub("<id>", text)
    text = _NUMBER_RE.sub("<n>", text)
    text = text.lower()
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text


def fingerprint_error(error_type: str, error_message: str) -> str:
    """Return a stable SHA-256 fingerprint for an error type and message."""

    normalized_type = _validate_text(
        error_type,
        field_name="error_type",
        max_length=MAX_ERROR_TYPE_LENGTH,
    ).strip().lower().rsplit(".", 1)[-1]
    if not isinstance(error_message, str):
        raise ExecutionValidationError(
            "error_message must be a string",
            details={"value_type": type(error_message).__name__},
        )
    normalized_message = normalize_error_message(error_message)
    payload = f"{normalized_type}\x00{normalized_message}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def fingerprint_exception(exc: BaseException) -> str:
    """Return the error fingerprint for an exception instance."""

    if not isinstance(exc, BaseException):
        raise ExecutionValidationError("exc must be a BaseException")
    message = str(exc) or type(exc).__name__
    return fingerprint_error(type(exc).__name__, message)


@dataclass(frozen=True, slots=True)
class FailureRecord:
    """One failed attempt in a dead-letter entry's failure history."""

    attempt: int
    error_type: str
    error_message: str
    timestamp: datetime
    worker_id: str | None = None
    error_code: str | None = None
    fingerprint: str = ""

    def __post_init__(self) -> None:
        attempt = _coerce_positive_int(self.attempt, field_name="attempt")
        error_type = _validate_text(
            self.error_type,
            field_name="error_type",
            max_length=MAX_ERROR_TYPE_LENGTH,
        )
        if not isinstance(self.error_message, str):
            raise ExecutionValidationError(
                "error_message must be a string",
                details={"value_type": type(self.error_message).__name__},
            )
        if len(self.error_message) > MAX_ERROR_MESSAGE_LENGTH:
            raise ExecutionValidationError(
                f"error_message must not exceed {MAX_ERROR_MESSAGE_LENGTH} characters",
                details={"length": len(self.error_message)},
            )
        timestamp = _normalize_datetime(self.timestamp, field_name="timestamp")
        worker_id = _validate_optional_text(self.worker_id, field_name="worker_id")
        error_code = _validate_optional_text(
            self.error_code,
            field_name="error_code",
            max_length=MAX_ERROR_TYPE_LENGTH,
        )
        if self.fingerprint == "":
            fingerprint = fingerprint_error(error_type, self.error_message)
        else:
            fingerprint = _validate_text(
                self.fingerprint,
                field_name="fingerprint",
                max_length=128,
            )
        object.__setattr__(self, "attempt", attempt)
        object.__setattr__(self, "error_type", error_type)
        object.__setattr__(self, "timestamp", timestamp)
        object.__setattr__(self, "worker_id", worker_id)
        object.__setattr__(self, "error_code", error_code)
        object.__setattr__(self, "fingerprint", fingerprint)

    @property
    def worker(self) -> str | None:
        """Alias for :attr:`worker_id`."""

        return self.worker_id

    @property
    def error_fingerprint(self) -> str:
        """Alias for :attr:`fingerprint`."""

        return self.fingerprint

    @classmethod
    def from_exception(
        cls,
        exc: BaseException,
        *,
        attempt: int,
        timestamp: datetime,
        worker_id: str | None = None,
    ) -> FailureRecord:
        """Build a failure record from an exception instance."""

        if not isinstance(exc, BaseException):
            raise ExecutionValidationError("exc must be a BaseException")
        error_code = getattr(exc, "code", None)
        if not isinstance(error_code, str):
            error_code = None
        return cls(
            attempt=attempt,
            error_type=type(exc).__name__,
            error_message=str(exc) or type(exc).__name__,
            timestamp=timestamp,
            worker_id=worker_id,
            error_code=error_code,
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "attempt": self.attempt,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "timestamp": _format_datetime(self.timestamp),
            "worker_id": self.worker_id,
            "error_code": self.error_code,
            "fingerprint": self.fingerprint,
        }

    @classmethod
    def from_dict(cls, data: object) -> FailureRecord:
        """Reconstruct a failure record from a dictionary."""

        if not isinstance(data, Mapping):
            raise ExecutionValidationError("failure record must be a mapping")
        if "timestamp" not in data:
            raise ExecutionValidationError("failure record is missing timestamp")
        for required in ("attempt", "error_type", "error_message"):
            if required not in data:
                raise ExecutionValidationError(
                    f"failure record is missing {required}",
                    details={"field": required},
                )
        worker = data.get("worker_id", data.get("worker"))
        return cls(
            attempt=data["attempt"],
            error_type=data["error_type"],
            error_message=data["error_message"],
            timestamp=_parse_datetime(data["timestamp"], field_name="timestamp"),
            worker_id=worker,
            error_code=data.get("error_code"),
            fingerprint=data.get("fingerprint", ""),
        )


@dataclass(frozen=True, slots=True)
class DeadLetterEntry:
    """Immutable dead-letter record with an envelope snapshot and failure history.

    ``envelope`` is stored as a deep-copied JSON snapshot. When a
    :class:`~flowforge.execution.envelope.TaskEnvelope` is supplied it is
    converted with :func:`envelope_to_dict`. ``failures`` contains every failed
    attempt record; ``first_failed_at`` and ``last_failed_at`` are derived from
    those timestamps when not supplied explicitly.
    """

    entry_id: str
    envelope: dict[str, Any]
    failures: tuple[FailureRecord, ...] = ()
    first_failed_at: datetime | None = None
    last_failed_at: datetime | None = None
    poison_score: float = 0.0

    def __post_init__(self) -> None:
        entry_id = _validate_text(self.entry_id, field_name="entry_id")

        raw_envelope = self.envelope
        if isinstance(raw_envelope, TaskEnvelope):
            envelope = _clone_json_object(
                envelope_to_dict(raw_envelope),
                field_name="envelope",
            )
        elif isinstance(raw_envelope, Mapping):
            envelope = _clone_json_object(raw_envelope, field_name="envelope")
        else:
            raise ExecutionValidationError(
                "envelope must be a TaskEnvelope or mapping snapshot",
                details={"value_type": type(raw_envelope).__name__},
            )

        raw_failures = self.failures
        if raw_failures is None:
            raw_failures = ()
        if isinstance(raw_failures, (str, bytes)) or not isinstance(raw_failures, Iterable):
            raise ExecutionValidationError("failures must be an iterable of FailureRecord")
        failures: list[FailureRecord] = []
        for item in raw_failures:
            if isinstance(item, FailureRecord):
                failures.append(item)
            elif isinstance(item, Mapping):
                failures.append(FailureRecord.from_dict(item))
            else:
                raise ExecutionValidationError(
                    "failures must contain FailureRecord instances or mappings",
                    details={"value_type": type(item).__name__},
                )
        failure_tuple = tuple(failures)

        first_failed_at = (
            None
            if self.first_failed_at is None
            else _normalize_datetime(self.first_failed_at, field_name="first_failed_at")
        )
        last_failed_at = (
            None
            if self.last_failed_at is None
            else _normalize_datetime(self.last_failed_at, field_name="last_failed_at")
        )
        if failure_tuple:
            timestamps = [record.timestamp for record in failure_tuple]
            if first_failed_at is None:
                first_failed_at = min(timestamps)
            if last_failed_at is None:
                last_failed_at = max(timestamps)
        elif first_failed_at is not None and last_failed_at is None:
            last_failed_at = first_failed_at
        if (
            first_failed_at is not None
            and last_failed_at is not None
            and first_failed_at > last_failed_at
        ):
            raise ExecutionValidationError(
                "first_failed_at must not be later than last_failed_at",
                details={"field": "first_failed_at"},
            )

        poison_score = _coerce_finite_float(
            self.poison_score,
            field_name="poison_score",
            minimum=0.0,
            maximum=1.0,
        )
        object.__setattr__(self, "entry_id", entry_id)
        object.__setattr__(self, "envelope", envelope)
        object.__setattr__(self, "failures", failure_tuple)
        object.__setattr__(self, "first_failed_at", first_failed_at)
        object.__setattr__(self, "last_failed_at", last_failed_at)
        object.__setattr__(self, "poison_score", poison_score)

    def _envelope_text(self, key: str) -> str | None:
        value = self.envelope.get(key)
        return value if isinstance(value, str) and value else None

    @property
    def task_id(self) -> str:
        """Task ID from the envelope snapshot, falling back to the entry ID."""

        return self._envelope_text("task_id") or self.entry_id

    @property
    def workflow_id(self) -> str | None:
        """Workflow ID from the envelope snapshot."""

        return self._envelope_text("workflow_id")

    @property
    def run_id(self) -> str | None:
        """Run ID from the envelope snapshot."""

        return self._envelope_text("run_id")

    @property
    def node_id(self) -> str | None:
        """Node ID from the envelope snapshot."""

        return self._envelope_text("node_id")

    @property
    def tenant_id(self) -> str | None:
        """Tenant ID from the envelope snapshot."""

        return self._envelope_text("tenant_id")

    @property
    def attempts(self) -> int:
        """Number of recorded failed attempts."""

        return len(self.failures)

    @property
    def failure_history(self) -> tuple[FailureRecord, ...]:
        """Alias for :attr:`failures`."""

        return self.failures

    @property
    def attempt_records(self) -> tuple[FailureRecord, ...]:
        """Alias for :attr:`failures` expressed as attempt records."""

        return self.failures

    @property
    def error_type(self) -> str | None:
        """Error type of the most recent failed attempt."""

        return self.failures[-1].error_type if self.failures else None

    @property
    def error_fingerprint(self) -> str | None:
        """Error fingerprint of the most recent failed attempt."""

        return self.failures[-1].fingerprint if self.failures else None

    @property
    def is_poison(self) -> bool:
        """Whether ``poison_score`` meets the default poison threshold."""

        return self.poison_score >= DEFAULT_POISON_SCORE_THRESHOLD

    def with_poison_score(self, score: float) -> DeadLetterEntry:
        """Return a copy carrying a validated poison score."""

        return replace(self, poison_score=score)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "entry_id": self.entry_id,
            "envelope": copy.deepcopy(self.envelope),
            "failures": [record.to_dict() for record in self.failures],
            "first_failed_at": _format_datetime(self.first_failed_at),
            "last_failed_at": _format_datetime(self.last_failed_at),
            "poison_score": self.poison_score,
        }

    @classmethod
    def from_dict(cls, data: object) -> DeadLetterEntry:
        """Reconstruct a dead-letter entry from a dictionary snapshot."""

        if not isinstance(data, Mapping):
            raise ExecutionValidationError("dead-letter entry must be a mapping")
        for required in ("entry_id", "envelope"):
            if required not in data:
                raise ExecutionValidationError(
                    f"dead-letter entry is missing {required}",
                    details={"field": required},
                )
        raw_failures = data.get("failures", data.get("failure_history", ()))
        first_raw = data.get("first_failed_at")
        last_raw = data.get("last_failed_at")
        return cls(
            entry_id=data["entry_id"],
            envelope=data["envelope"],
            failures=raw_failures,
            first_failed_at=(
                None
                if first_raw is None
                else _parse_datetime(first_raw, field_name="first_failed_at")
            ),
            last_failed_at=(
                None
                if last_raw is None
                else _parse_datetime(last_raw, field_name="last_failed_at")
            ),
            poison_score=data.get("poison_score", 0.0),
        )


@runtime_checkable
class DeadLetterStore(Protocol):
    """Storage contract for dead-letter entries."""

    def put(self, entry: DeadLetterEntry) -> DeadLetterEntry:
        """Persist *entry* and return the stored snapshot."""

    def get(self, entry_id: str) -> DeadLetterEntry | None:
        """Return the entry for *entry_id*, or ``None`` when absent."""

    def list(
        self,
        *,
        workflow_id: str | None = None,
        tenant_id: str | None = None,
        error_type: str | None = None,
        error_fingerprint: str | None = None,
        min_poison_score: float | None = None,
        poison_only: bool = False,
        limit: int = 100,
        offset: int = 0,
        oldest_first: bool = False,
    ) -> list[DeadLetterEntry]:
        """Return a filtered, paginated page of entries."""

    def delete(self, entry_id: str) -> bool:
        """Delete *entry_id* and return whether it existed."""

    def purge_older_than(self, cutoff: datetime) -> int:
        """Remove entries whose last failure is older than *cutoff*."""

    def purge(
        self,
        older_than: datetime | Duration,
        *,
        now: datetime | None = None,
    ) -> int:
        """Remove entries older than a cutoff datetime or relative duration."""

    def stats(self) -> DeadLetterStoreStats:
        """Return aggregate store statistics."""

    def stats_by_error_type(self) -> dict[str, int]:
        """Return entry counts keyed by primary error type."""


class InMemoryDeadLetterStore:
    """Thread-safe in-memory implementation of :class:`DeadLetterStore`."""

    def __init__(self, *, clock: object | None = None) -> None:
        self._entries: dict[str, DeadLetterEntry] = {}
        self._lock = threading.RLock()
        self._clock = _resolve_datetime_clock(clock)
        self._puts = 0
        self._deletes = 0
        self._purges = 0
        self._get_hits = 0
        self._get_misses = 0

    @staticmethod
    def _clone(entry: DeadLetterEntry) -> DeadLetterEntry:
        return DeadLetterEntry.from_dict(entry.to_dict())

    def put(self, entry: DeadLetterEntry) -> DeadLetterEntry:
        """Store *entry* (upserting by ``entry_id``) and return a safe clone."""

        if not isinstance(entry, DeadLetterEntry):
            raise ExecutionValidationError("entry must be a DeadLetterEntry")
        stored = self._clone(entry)
        with self._lock:
            self._entries[stored.entry_id] = stored
            self._puts += 1
            return self._clone(stored)

    def get(self, entry_id: str) -> DeadLetterEntry | None:
        """Return a safe clone of *entry_id*, or ``None``."""

        normalized = _validate_text(entry_id, field_name="entry_id")
        with self._lock:
            entry = self._entries.get(normalized)
            if entry is None:
                self._get_misses += 1
                return None
            self._get_hits += 1
            return self._clone(entry)

    @staticmethod
    def _validate_filters(
        *,
        workflow_id: str | None,
        tenant_id: str | None,
        error_type: str | None,
        error_fingerprint: str | None,
        min_poison_score: float | None,
        poison_only: bool,
    ) -> tuple[str | None, str | None, str | None, str | None, float | None, bool]:
        workflow = (
            None
            if workflow_id is None
            else _validate_text(workflow_id, field_name="workflow_id")
        )
        tenant = (
            None if tenant_id is None else _validate_text(tenant_id, field_name="tenant_id")
        )
        error = (
            None
            if error_type is None
            else _validate_text(
                error_type,
                field_name="error_type",
                max_length=MAX_ERROR_TYPE_LENGTH,
            )
        )
        fingerprint = (
            None
            if error_fingerprint is None
            else _validate_text(
                error_fingerprint,
                field_name="error_fingerprint",
                max_length=128,
            )
        )
        minimum_score = (
            None
            if min_poison_score is None
            else _coerce_finite_float(
                min_poison_score,
                field_name="min_poison_score",
                minimum=0.0,
                maximum=1.0,
            )
        )
        if not isinstance(poison_only, bool):
            raise ExecutionValidationError("poison_only must be a boolean")
        return workflow, tenant, error, fingerprint, minimum_score, poison_only

    @staticmethod
    def _matches(
        entry: DeadLetterEntry,
        *,
        workflow_id: str | None,
        tenant_id: str | None,
        error_type: str | None,
        error_fingerprint: str | None,
        min_poison_score: float | None,
        poison_only: bool,
    ) -> bool:
        if workflow_id is not None and entry.workflow_id != workflow_id:
            return False
        if tenant_id is not None and entry.tenant_id != tenant_id:
            return False
        if error_type is not None and not any(
            record.error_type == error_type for record in entry.failures
        ):
            return False
        if error_fingerprint is not None and not any(
            record.fingerprint == error_fingerprint for record in entry.failures
        ):
            return False
        if min_poison_score is not None and entry.poison_score < min_poison_score:
            return False
        if poison_only and entry.poison_score < DEFAULT_POISON_SCORE_THRESHOLD:
            return False
        return True

    def list(
        self,
        *,
        workflow_id: str | None = None,
        tenant_id: str | None = None,
        error_type: str | None = None,
        error_fingerprint: str | None = None,
        min_poison_score: float | None = None,
        poison_only: bool = False,
        limit: int = 100,
        offset: int = 0,
        oldest_first: bool = False,
    ) -> list[DeadLetterEntry]:
        """Return a filtered, stable page of dead-letter entries."""

        workflow, tenant, error, fingerprint, minimum_score, poison = (
            self._validate_filters(
                workflow_id=workflow_id,
                tenant_id=tenant_id,
                error_type=error_type,
                error_fingerprint=error_fingerprint,
                min_poison_score=min_poison_score,
                poison_only=poison_only,
            )
        )
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE_LIMIT:
            raise ExecutionValidationError(
                f"limit must be an integer between 1 and {MAX_PAGE_LIMIT}",
                details={"value": repr(limit)},
            )
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ExecutionValidationError(
                "offset must be a non-negative integer",
                details={"value": repr(offset)},
            )
        if not isinstance(oldest_first, bool):
            raise ExecutionValidationError("oldest_first must be a boolean")

        with self._lock:
            matching = [
                entry
                for entry in self._entries.values()
                if self._matches(
                    entry,
                    workflow_id=workflow,
                    tenant_id=tenant,
                    error_type=error,
                    error_fingerprint=fingerprint,
                    min_poison_score=minimum_score,
                    poison_only=poison,
                )
            ]
        matching.sort(key=lambda entry: entry.entry_id)
        matching.sort(
            key=lambda entry: entry.last_failed_at or _EPOCH,
            reverse=not oldest_first,
        )
        page = matching[offset : offset + limit]
        return [self._clone(entry) for entry in page]

    def list_entries(
        self,
        *,
        workflow_id: str | None = None,
        tenant_id: str | None = None,
        error_type: str | None = None,
        error_fingerprint: str | None = None,
        min_poison_score: float | None = None,
        poison_only: bool = False,
        limit: int = 100,
        offset: int = 0,
        oldest_first: bool = False,
    ) -> list[DeadLetterEntry]:
        """Alias for :meth:`list` for callers avoiding the built-in name."""

        return self.list(
            workflow_id=workflow_id,
            tenant_id=tenant_id,
            error_type=error_type,
            error_fingerprint=error_fingerprint,
            min_poison_score=min_poison_score,
            poison_only=poison_only,
            limit=limit,
            offset=offset,
            oldest_first=oldest_first,
        )

    def count(
        self,
        *,
        workflow_id: str | None = None,
        tenant_id: str | None = None,
        error_type: str | None = None,
        error_fingerprint: str | None = None,
        min_poison_score: float | None = None,
        poison_only: bool = False,
    ) -> int:
        """Count entries matching the supplied filters."""

        workflow, tenant, error, fingerprint, minimum_score, poison = (
            self._validate_filters(
                workflow_id=workflow_id,
                tenant_id=tenant_id,
                error_type=error_type,
                error_fingerprint=error_fingerprint,
                min_poison_score=min_poison_score,
                poison_only=poison_only,
            )
        )
        with self._lock:
            return sum(
                1
                for entry in self._entries.values()
                if self._matches(
                    entry,
                    workflow_id=workflow,
                    tenant_id=tenant,
                    error_type=error,
                    error_fingerprint=fingerprint,
                    min_poison_score=minimum_score,
                    poison_only=poison,
                )
            )

    def delete(self, entry_id: str) -> bool:
        """Delete *entry_id* and return whether it existed."""

        normalized = _validate_text(entry_id, field_name="entry_id")
        with self._lock:
            existed = self._entries.pop(normalized, None) is not None
            if existed:
                self._deletes += 1
            return existed

    def purge_older_than(self, cutoff: datetime) -> int:
        """Remove entries whose last failure is strictly older than *cutoff*."""

        normalized_cutoff = _normalize_datetime(cutoff, field_name="cutoff")
        with self._lock:
            expired = [
                entry_id
                for entry_id, entry in self._entries.items()
                if entry.last_failed_at is not None
                and entry.last_failed_at < normalized_cutoff
            ]
            for entry_id in expired:
                del self._entries[entry_id]
            self._purges += len(expired)
            return len(expired)

    def purge(
        self,
        older_than: datetime | Duration,
        *,
        now: datetime | None = None,
    ) -> int:
        """Remove entries older than a cutoff datetime or relative duration."""

        if isinstance(older_than, datetime):
            cutoff = _normalize_datetime(older_than, field_name="older_than")
        else:
            if isinstance(older_than, bool) or not isinstance(older_than, (int, float, timedelta)):
                raise ExecutionValidationError(
                    "older_than must be a datetime or duration",
                    details={"value_type": type(older_than).__name__},
                )
            seconds = (
                older_than.total_seconds()
                if isinstance(older_than, timedelta)
                else _coerce_finite_float(older_than, field_name="older_than", minimum=0.0)
            )
            if not math.isfinite(seconds) or seconds < 0.0:
                raise ExecutionValidationError("older_than duration must be non-negative")
            current = (
                self._clock()
                if now is None
                else _normalize_datetime(now, field_name="now")
            )
            cutoff = current - timedelta(seconds=seconds)
        return self.purge_older_than(cutoff)

    def stats(self) -> DeadLetterStoreStats:
        """Return aggregate statistics, including counts by primary error type."""

        with self._lock:
            entries = list(self._entries.values())
            by_error_type: dict[str, int] = {}
            by_fingerprint: dict[str, int] = {}
            poison_entries = 0
            total_failures = 0
            oldest: datetime | None = None
            newest: datetime | None = None
            for entry in entries:
                total_failures += len(entry.failures)
                primary_type = entry.error_type or "unknown"
                by_error_type[primary_type] = by_error_type.get(primary_type, 0) + 1
                primary_fp = entry.error_fingerprint or "unknown"
                by_fingerprint[primary_fp] = by_fingerprint.get(primary_fp, 0) + 1
                if entry.poison_score >= DEFAULT_POISON_SCORE_THRESHOLD:
                    poison_entries += 1
                timestamp = entry.last_failed_at
                if timestamp is not None:
                    if oldest is None or timestamp < oldest:
                        oldest = timestamp
                    if newest is None or timestamp > newest:
                        newest = timestamp
            return DeadLetterStoreStats(
                total=len(entries),
                total_failures=total_failures,
                by_error_type=dict(sorted(by_error_type.items())),
                by_fingerprint=dict(sorted(by_fingerprint.items())),
                poison_entries=poison_entries,
                oldest_failed_at=oldest,
                newest_failed_at=newest,
                puts=self._puts,
                deletes=self._deletes,
                purges=self._purges,
                get_hits=self._get_hits,
                get_misses=self._get_misses,
            )

    def stats_by_error_type(self) -> dict[str, int]:
        """Return a copy of entry counts keyed by primary error type."""

        return dict(self.stats().by_error_type)

    def clear(self) -> int:
        """Remove all entries and return the number removed."""

        with self._lock:
            count = len(self._entries)
            self._entries.clear()
            return count

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


class PoisonKind(StrEnum):
    """Poison classification for a dead-letter entry."""

    NONE = "none"
    REPEATED_IDENTICAL = "repeated_identical"
    CROSS_TASK = "cross_task"
    CRASH_LOOP = "crash_loop"


@dataclass(frozen=True, slots=True)
class PoisonAssessment:
    """Result of inspecting one dead-letter entry for poison signatures."""

    entry_id: str
    poison: bool
    kind: PoisonKind
    score: float
    reason: str
    repeated_count: int
    distinct_tasks: int
    dominant_fingerprint: str | None
    signatures: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "entry_id": self.entry_id,
            "poison": self.poison,
            "kind": str(self.kind),
            "score": self.score,
            "reason": self.reason,
            "repeated_count": self.repeated_count,
            "distinct_tasks": self.distinct_tasks,
            "dominant_fingerprint": self.dominant_fingerprint,
            "signatures": list(self.signatures),
        }


class PoisonDetector:
    """Classify repeated identical failures and crash-loop signatures.

    A signature is identified by the normalized error fingerprint. A single
    entry is considered poison when the same fingerprint is repeated at least
    ``repeated_failure_threshold`` times across attempts, or when the same
    fingerprint appears across at least ``cross_task_threshold`` distinct task
    IDs in the supplied context. When both thresholds are met the classification
    is :attr:`PoisonKind.CRASH_LOOP`.
    """

    def __init__(
        self,
        *,
        repeated_failure_threshold: int = 3,
        cross_task_threshold: int = 2,
        window_seconds: float | None = None,
        clock: object | None = None,
    ) -> None:
        self._repeated_threshold = _coerce_positive_int(
            repeated_failure_threshold,
            field_name="repeated_failure_threshold",
        )
        self._cross_task_threshold = _coerce_positive_int(
            cross_task_threshold,
            field_name="cross_task_threshold",
        )
        self._window_seconds = (
            None
            if window_seconds is None
            else _coerce_finite_float(
                window_seconds,
                field_name="window_seconds",
                minimum=0.0,
            )
        )
        self._has_clock = clock is not None
        self._clock = _resolve_datetime_clock(clock)

    @property
    def repeated_failure_threshold(self) -> int:
        """Minimum identical failures within one entry to flag poison."""

        return self._repeated_threshold

    @property
    def cross_task_threshold(self) -> int:
        """Minimum distinct task IDs sharing a fingerprint to flag poison."""

        return self._cross_task_threshold

    def _select_entries(
        self,
        entry: DeadLetterEntry,
        context: Iterable[DeadLetterEntry],
    ) -> list[DeadLetterEntry]:
        by_id: dict[str, DeadLetterEntry] = {}
        for item in context:
            if not isinstance(item, DeadLetterEntry):
                raise ExecutionValidationError("context must contain DeadLetterEntry objects")
            by_id[item.entry_id] = item
        by_id[entry.entry_id] = entry
        if self._window_seconds is None:
            return list(by_id.values())
        if self._has_clock:
            reference: datetime | None = self._clock()
        else:
            reference = entry.last_failed_at or entry.first_failed_at
            if reference is None:
                timestamps = [
                    item.last_failed_at
                    for item in by_id.values()
                    if item.last_failed_at is not None
                ]
                reference = max(timestamps) if timestamps else None
        selected: list[DeadLetterEntry] = []
        for item in by_id.values():
            if item.entry_id == entry.entry_id or reference is None:
                selected.append(item)
                continue
            if item.last_failed_at is None:
                continue
            if abs((item.last_failed_at - reference).total_seconds()) <= self._window_seconds:
                selected.append(item)
        return selected

    @staticmethod
    def _task_sets(
        entries: Iterable[DeadLetterEntry],
    ) -> dict[str, set[str]]:
        task_sets: dict[str, set[str]] = defaultdict(set)
        for entry in entries:
            task_key = entry.task_id or entry.entry_id
            for record in entry.failures:
                task_sets[record.fingerprint].add(task_key)
        return task_sets

    def _assess_with_task_sets(
        self,
        entry: DeadLetterEntry,
        task_sets: Mapping[str, set[str]],
    ) -> PoisonAssessment:
        if not entry.failures:
            return PoisonAssessment(
                entry_id=entry.entry_id,
                poison=False,
                kind=PoisonKind.NONE,
                score=0.0,
                reason="no failure history",
                repeated_count=0,
                distinct_tasks=0,
                dominant_fingerprint=None,
                signatures=(),
            )
        counts = Counter(record.fingerprint for record in entry.failures)
        candidates = sorted(counts)

        def rank(fingerprint: str) -> tuple[int, int, int]:
            distinct = len(task_sets.get(fingerprint, set()))
            return (
                1 if distinct >= self._cross_task_threshold else 0,
                counts[fingerprint],
                distinct,
            )

        dominant = candidates[0]
        for candidate in candidates[1:]:
            if rank(candidate) > rank(dominant):
                dominant = candidate
        repeated_count = counts[dominant]
        distinct_tasks = len(task_sets.get(dominant, set()))
        repeated_ok = repeated_count >= self._repeated_threshold
        cross_ok = distinct_tasks >= self._cross_task_threshold

        signatures: list[str] = []
        if repeated_ok:
            signatures.append("repeated_identical")
        if cross_ok:
            signatures.append("cross_task")

        if repeated_ok and cross_ok:
            kind = PoisonKind.CRASH_LOOP
            reason = "same error fingerprint repeated across attempts and tasks"
        elif repeated_ok:
            kind = PoisonKind.REPEATED_IDENTICAL
            reason = "same error fingerprint repeated across attempts"
        elif cross_ok:
            kind = PoisonKind.CROSS_TASK
            reason = "same error fingerprint repeated across tasks"
        else:
            kind = PoisonKind.NONE
            reason = "no poison signature detected"

        rep_ratio = min(1.0, repeated_count / self._repeated_threshold)
        if self._cross_task_threshold <= 1:
            cross_ratio = 1.0 if distinct_tasks >= 1 else 0.0
        else:
            cross_ratio = min(
                1.0,
                max(0, distinct_tasks - 1) / (self._cross_task_threshold - 1),
            )
        base_score = 0.5 * rep_ratio + 0.5 * cross_ratio
        poison = kind is not PoisonKind.NONE
        if kind is PoisonKind.CRASH_LOOP:
            score = max(0.9, base_score)
        elif poison:
            score = max(0.75, base_score)
        else:
            score = min(0.49, base_score)
        return PoisonAssessment(
            entry_id=entry.entry_id,
            poison=poison,
            kind=kind,
            score=round(score, 4),
            reason=reason,
            repeated_count=repeated_count,
            distinct_tasks=distinct_tasks,
            dominant_fingerprint=dominant,
            signatures=tuple(signatures),
        )

    def assess(
        self,
        entry: DeadLetterEntry,
        *,
        context: Iterable[DeadLetterEntry] = (),
    ) -> PoisonAssessment:
        """Inspect *entry* with optional sibling context entries."""

        if not isinstance(entry, DeadLetterEntry):
            raise ExecutionValidationError("entry must be a DeadLetterEntry")
        selected = self._select_entries(entry, context)
        task_sets = self._task_sets(selected)
        return self._assess_with_task_sets(entry, task_sets)

    def inspect(
        self,
        entry: DeadLetterEntry,
        *,
        context: Iterable[DeadLetterEntry] = (),
    ) -> PoisonAssessment:
        """Alias for :meth:`assess`."""

        return self.assess(entry, context=context)

    def classify(
        self,
        entry: DeadLetterEntry,
        *,
        context: Iterable[DeadLetterEntry] = (),
    ) -> PoisonAssessment:
        """Alias for :meth:`assess`."""

        return self.assess(entry, context=context)

    def score(
        self,
        entry: DeadLetterEntry,
        *,
        context: Iterable[DeadLetterEntry] = (),
    ) -> float:
        """Return the normalized poison score for *entry*."""

        return self.assess(entry, context=context).score

    def is_poison(
        self,
        entry: DeadLetterEntry,
        *,
        context: Iterable[DeadLetterEntry] = (),
    ) -> bool:
        """Return whether *entry* matches a poison signature."""

        return self.assess(entry, context=context).poison

    def scan(
        self,
        entries: Iterable[DeadLetterEntry],
    ) -> dict[str, PoisonAssessment]:
        """Assess every entry, using the full list as cross-task context."""

        materialized = list(entries)
        for entry in materialized:
            if not isinstance(entry, DeadLetterEntry):
                raise ExecutionValidationError("entries must contain DeadLetterEntry objects")
        if self._window_seconds is None:
            unique: dict[str, DeadLetterEntry] = {}
            for entry in materialized:
                unique[entry.entry_id] = entry
            task_sets = self._task_sets(unique.values())
            return {
                entry.entry_id: self._assess_with_task_sets(entry, task_sets)
                for entry in materialized
            }
        return {
            entry.entry_id: self.assess(entry, context=materialized)
            for entry in materialized
        }

    def detect(
        self,
        entries: Iterable[DeadLetterEntry],
    ) -> dict[str, PoisonAssessment]:
        """Alias for :meth:`scan`."""

        return self.scan(entries)

    def find_poison(
        self,
        entries: Iterable[DeadLetterEntry],
    ) -> list[DeadLetterEntry]:
        """Return entries classified as poison in input order."""

        materialized = list(entries)
        assessments = self.scan(materialized)
        return [entry for entry in materialized if assessments[entry.entry_id].poison]

    def apply_scores(
        self,
        entries: Iterable[DeadLetterEntry],
    ) -> list[DeadLetterEntry]:
        """Return copies of entries with ``poison_score`` set by detection."""

        materialized = list(entries)
        assessments = self.scan(materialized)
        return [
            entry.with_poison_score(assessments[entry.entry_id].score)
            for entry in materialized
        ]


class ReplaySkipReason(StrEnum):
    """Reason an entry was excluded from a replay plan."""

    POISON = "poison"
    MAX_BATCH = "max_batch"
    INVALID_ENVELOPE = "invalid_envelope"
    DUPLICATE = "duplicate"
    DUPLICATE_TASK_ID = "duplicate_task_id"


@dataclass(frozen=True, slots=True)
class ReplaySkip:
    """One entry excluded from a replay plan with its reason."""

    entry_id: str
    reason: ReplaySkipReason
    detail: str
    poison_score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "entry_id": self.entry_id,
            "reason": str(self.reason),
            "detail": self.detail,
            "poison_score": self.poison_score,
        }


@dataclass(frozen=True, slots=True)
class ReplayItem:
    """One scheduled replay of a dead-letter entry."""

    entry_id: str
    sequence: int
    scheduled_at: datetime
    envelope: dict[str, Any]
    original_task_id: str
    task_id: str
    workflow_id: str
    tenant_id: str | None
    idempotency_key: str
    attempt: int
    fencing_token: int
    forced_poison: bool = False
    poison_score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "entry_id": self.entry_id,
            "sequence": self.sequence,
            "scheduled_at": _format_datetime(self.scheduled_at),
            "envelope": copy.deepcopy(self.envelope),
            "original_task_id": self.original_task_id,
            "task_id": self.task_id,
            "workflow_id": self.workflow_id,
            "tenant_id": self.tenant_id,
            "idempotency_key": self.idempotency_key,
            "attempt": self.attempt,
            "fencing_token": self.fencing_token,
            "forced_poison": self.forced_poison,
            "poison_score": self.poison_score,
        }


@dataclass(frozen=True, slots=True)
class ReplayPlan:
    """Immutable replay schedule and dry-run-capable report."""

    plan_id: str
    created_at: datetime
    dry_run: bool
    items: tuple[ReplayItem, ...]
    skipped: tuple[ReplaySkip, ...]
    total_entries: int
    max_batch_size: int
    rate_limit_per_second: float | None
    min_interval_seconds: float
    force_poison: bool
    skip_poison: bool

    @property
    def scheduled_count(self) -> int:
        """Number of entries scheduled for replay."""

        return len(self.items)

    @property
    def skipped_count(self) -> int:
        """Number of entries excluded from replay."""

        return len(self.skipped)

    @property
    def spacing_seconds(self) -> float:
        """Minimum spacing between scheduled replays."""

        if self.rate_limit_per_second is None or self.rate_limit_per_second <= 0.0:
            return self.min_interval_seconds
        return max(self.min_interval_seconds, 1.0 / self.rate_limit_per_second)

    def to_dict(self) -> dict[str, Any]:
        """Return the full dry-run / execution plan report."""

        return {
            "plan_id": self.plan_id,
            "created_at": _format_datetime(self.created_at),
            "dry_run": self.dry_run,
            "total_entries": self.total_entries,
            "scheduled_count": self.scheduled_count,
            "skipped_count": self.skipped_count,
            "max_batch_size": self.max_batch_size,
            "rate_limit_per_second": self.rate_limit_per_second,
            "min_interval_seconds": self.min_interval_seconds,
            "spacing_seconds": self.spacing_seconds,
            "force_poison": self.force_poison,
            "skip_poison": self.skip_poison,
            "items": [item.to_dict() for item in self.items],
            "skipped": [skip.to_dict() for skip in self.skipped],
        }

    def report(self) -> dict[str, Any]:
        """Alias for :meth:`to_dict`."""

        return self.to_dict()


def _default_replay_task_id(entry_id: str) -> str:
    candidate = f"replay-{entry_id}"
    if len(candidate) <= MAX_IDENTIFIER_LENGTH and not _has_control_characters(candidate):
        return candidate
    digest = hashlib.sha256(entry_id.encode("utf-8")).hexdigest()[:32]
    return f"replay-{digest}"


def _replay_idempotency_key(entry_id: str) -> str:
    candidate = f"replay:{entry_id}"
    if len(candidate) <= 255 and not _has_control_characters(candidate):
        return candidate
    digest = hashlib.sha256(entry_id.encode("utf-8")).hexdigest()
    return f"replay:{digest[:64]}"


class ReplayPlanner:
    """Build a safe replay schedule from selected dead-letter entries.

    Safety controls include a maximum batch size, optional rate-limit spacing,
    poison skipping (overridable with ``force_poison``), attempt and fencing
    resets, and independent control over task IDs and idempotency keys. Plans
    are immutable and can be generated as dry-run reports before execution.
    """

    def __init__(
        self,
        *,
        max_batch_size: int = 100,
        rate_limit_per_second: float | None = None,
        min_interval_seconds: float = 0.0,
        skip_poison: bool = True,
        force_poison: bool = False,
        reset_attempts: bool = True,
        reset_fencing: bool = True,
        new_task_ids: bool = True,
        preserve_idempotency_key: bool = True,
        reset_deadline: bool = True,
        max_attempts: int | None = None,
        poison_detector: PoisonDetector | None = None,
        poison_score_threshold: float = DEFAULT_POISON_SCORE_THRESHOLD,
        dry_run: bool = False,
        clock: object | None = None,
        task_id_generator: Callable[[DeadLetterEntry, int], str] | None = None,
    ) -> None:
        self._max_batch_size = _coerce_positive_int(
            max_batch_size, field_name="max_batch_size"
        )
        if rate_limit_per_second is None:
            self._rate_limit: float | None = None
        else:
            self._rate_limit = _coerce_finite_float(
                rate_limit_per_second,
                field_name="rate_limit_per_second",
                minimum=0.0,
            )
            if self._rate_limit == 0.0:
                raise ExecutionValidationError(
                    "rate_limit_per_second must be greater than 0"
                )
        self._min_interval = _coerce_finite_float(
            min_interval_seconds,
            field_name="min_interval_seconds",
            minimum=0.0,
        )
        for field_name, value in (
            ("skip_poison", skip_poison),
            ("force_poison", force_poison),
            ("reset_attempts", reset_attempts),
            ("reset_fencing", reset_fencing),
            ("new_task_ids", new_task_ids),
            ("preserve_idempotency_key", preserve_idempotency_key),
            ("reset_deadline", reset_deadline),
            ("dry_run", dry_run),
        ):
            if not isinstance(value, bool):
                raise ExecutionValidationError(f"{field_name} must be a boolean")
        self._skip_poison = skip_poison
        self._force_poison = force_poison
        self._reset_attempts = reset_attempts
        self._reset_fencing = reset_fencing
        self._new_task_ids = new_task_ids
        self._preserve_idempotency_key = preserve_idempotency_key
        self._reset_deadline = reset_deadline
        self._dry_run = dry_run
        self._max_attempts_override = (
            None
            if max_attempts is None
            else _coerce_positive_int(max_attempts, field_name="max_attempts")
        )
        if poison_detector is not None and not isinstance(poison_detector, PoisonDetector):
            raise ExecutionValidationError("poison_detector must be a PoisonDetector")
        self._poison_detector = poison_detector or PoisonDetector()
        self._poison_threshold = _coerce_finite_float(
            poison_score_threshold,
            field_name="poison_score_threshold",
            minimum=0.0,
            maximum=1.0,
        )
        self._clock = _resolve_datetime_clock(clock)
        if task_id_generator is not None and not callable(task_id_generator):
            raise ExecutionValidationError("task_id_generator must be callable or None")
        self._task_id_generator = task_id_generator
        self._counter_lock = threading.Lock()
        self._plan_counter = 0

    @property
    def spacing_seconds(self) -> float:
        """Effective minimum spacing between scheduled replays."""

        if self._rate_limit is None:
            return self._min_interval
        return max(self._min_interval, 1.0 / self._rate_limit)

    def _next_plan_id(self, now: datetime) -> str:
        with self._counter_lock:
            self._plan_counter += 1
            sequence = self._plan_counter
        stamp = now.strftime("%Y%m%dT%H%M%S")
        return f"replay-plan-{stamp}-{sequence:04d}"

    def _now(self, start_at: datetime | None) -> datetime:
        if start_at is None:
            return self._clock()
        return _normalize_datetime(start_at, field_name="start_at")

    def _preserved_deadline(
        self,
        snapshot: Mapping[str, Any],
        scheduled_at: datetime,
    ) -> datetime | None:
        raw = snapshot.get("deadline")
        if raw is None or self._reset_deadline:
            return None
        deadline = _parse_datetime(raw, field_name="deadline")
        if deadline <= scheduled_at:
            raise ExecutionValidationError(
                "preserved deadline is not after the replay schedule time",
                details={"field": "deadline"},
            )
        return deadline

    def _build_item(
        self,
        entry: DeadLetterEntry,
        sequence: int,
        scheduled_at: datetime,
        *,
        forced_poison: bool,
        poison_score: float,
    ) -> ReplayItem:
        snapshot = entry.envelope
        original_task_id = _validate_text(
            snapshot.get("task_id"),
            field_name="envelope.task_id",
        )
        workflow_id = _validate_text(
            snapshot.get("workflow_id"),
            field_name="envelope.workflow_id",
        )
        run_id = _validate_text(snapshot.get("run_id"), field_name="envelope.run_id")
        node_id = _validate_text(snapshot.get("node_id"), field_name="envelope.node_id")

        if not self._new_task_ids:
            task_id = original_task_id
        elif self._task_id_generator is not None:
            generated = self._task_id_generator(entry, sequence)
            task_id = _validate_text(generated, field_name="generated task_id")
        else:
            task_id = _default_replay_task_id(entry.entry_id)

        raw_attempt = snapshot.get("attempt", 1)
        original_attempt = _coerce_positive_int(raw_attempt, field_name="envelope.attempt")
        attempt = 1 if self._reset_attempts else original_attempt

        if self._max_attempts_override is not None:
            max_attempts = self._max_attempts_override
        else:
            max_attempts = _coerce_positive_int(
                snapshot.get("max_attempts", 3),
                field_name="envelope.max_attempts",
            )
        if attempt > max_attempts:
            raise ExecutionValidationError(
                "replay attempt exceeds max_attempts",
                details={"attempt": attempt, "max_attempts": max_attempts},
            )

        raw_fencing = snapshot.get("fencing_token", 0)
        original_fencing = _coerce_positive_int(
            raw_fencing,
            field_name="envelope.fencing_token",
            minimum=0,
        )
        fencing_token = 0 if self._reset_fencing else original_fencing

        original_key = snapshot.get("idempotency_key")
        if self._preserve_idempotency_key and isinstance(original_key, str) and original_key.strip():
            idempotency_key = _validate_text(
                original_key,
                field_name="envelope.idempotency_key",
                max_length=255,
            )
        elif self._preserve_idempotency_key:
            idempotency_key = make_idempotency_key(workflow_id, run_id, node_id)
        else:
            idempotency_key = _replay_idempotency_key(entry.entry_id)

        payload = snapshot.get("payload", {})
        if payload is None:
            payload = {}
        headers = snapshot.get("headers", {})
        if headers is None:
            headers = {}
        deadline = self._preserved_deadline(snapshot, scheduled_at)
        envelope = TaskEnvelope(
            task_id=task_id,
            workflow_id=workflow_id,
            run_id=run_id,
            node_id=node_id,
            tenant_id=snapshot.get("tenant_id"),
            payload=payload,
            headers=headers,
            priority=snapshot.get("priority", 1),
            attempt=attempt,
            max_attempts=max_attempts,
            created_at=scheduled_at,
            deadline=deadline,
            idempotency_key=idempotency_key,
            fencing_token=fencing_token,
            trace_id=snapshot.get("trace_id"),
            span_id=snapshot.get("span_id"),
            schema_version=snapshot.get("schema_version", 1),
        )
        envelope_document = envelope_to_dict(envelope)
        return ReplayItem(
            entry_id=entry.entry_id,
            sequence=sequence,
            scheduled_at=scheduled_at,
            envelope=envelope_document,
            original_task_id=original_task_id,
            task_id=task_id,
            workflow_id=workflow_id,
            tenant_id=snapshot.get("tenant_id")
            if isinstance(snapshot.get("tenant_id"), str)
            else None,
            idempotency_key=idempotency_key,
            attempt=attempt,
            fencing_token=fencing_token,
            forced_poison=forced_poison,
            poison_score=poison_score,
        )

    def plan(
        self,
        entries: Iterable[DeadLetterEntry],
        *,
        dry_run: bool | None = None,
        force_poison: bool | None = None,
        max_batch_size: int | None = None,
        start_at: datetime | None = None,
        plan_id: str | None = None,
    ) -> ReplayPlan:
        """Create an immutable replay plan for *entries*.

        Entries are considered in input order. Poison entries are skipped
        unless ``force_poison`` is true. Entries beyond ``max_batch_size`` (or
        the override) are recorded as skipped. Scheduled replay times start at
        ``start_at`` (or the planner clock) and advance by the configured
        spacing. A dry-run plan is fully populated for reporting but is never
        enqueued by :class:`ReplayExecutor`.
        """

        materialized = list(entries)
        for entry in materialized:
            if not isinstance(entry, DeadLetterEntry):
                raise ExecutionValidationError("entries must contain DeadLetterEntry objects")
        effective_dry_run = self._dry_run if dry_run is None else dry_run
        effective_force = self._force_poison if force_poison is None else force_poison
        if not isinstance(effective_dry_run, bool):
            raise ExecutionValidationError("dry_run must be a boolean")
        if not isinstance(effective_force, bool):
            raise ExecutionValidationError("force_poison must be a boolean")
        batch_limit = (
            self._max_batch_size
            if max_batch_size is None
            else _coerce_positive_int(max_batch_size, field_name="max_batch_size")
        )
        now = self._now(start_at)
        resolved_plan_id = (
            self._next_plan_id(now)
            if plan_id is None
            else _validate_text(plan_id, field_name="plan_id")
        )

        assessments = self._poison_detector.scan(materialized)
        spacing = self.spacing_seconds
        items: list[ReplayItem] = []
        skipped: list[ReplaySkip] = []
        seen_entry_ids: set[str] = set()
        seen_task_ids: set[str] = set()

        for entry in materialized:
            if entry.entry_id in seen_entry_ids:
                skipped.append(
                    ReplaySkip(
                        entry_id=entry.entry_id,
                        reason=ReplaySkipReason.DUPLICATE,
                        detail="entry ID appeared earlier in the same plan",
                        poison_score=entry.poison_score,
                    )
                )
                continue
            seen_entry_ids.add(entry.entry_id)

            assessment = assessments[entry.entry_id]
            poison_score = max(entry.poison_score, assessment.score)
            poison = assessment.poison or entry.poison_score >= self._poison_threshold
            if self._skip_poison and poison and not effective_force:
                skipped.append(
                    ReplaySkip(
                        entry_id=entry.entry_id,
                        reason=ReplaySkipReason.POISON,
                        detail=assessment.reason,
                        poison_score=poison_score,
                    )
                )
                continue
            if len(items) >= batch_limit:
                skipped.append(
                    ReplaySkip(
                        entry_id=entry.entry_id,
                        reason=ReplaySkipReason.MAX_BATCH,
                        detail=f"max batch size {batch_limit} reached",
                        poison_score=poison_score,
                    )
                )
                continue

            sequence = len(items)
            scheduled_at = now + timedelta(seconds=sequence * spacing)
            try:
                item = self._build_item(
                    entry,
                    sequence,
                    scheduled_at,
                    forced_poison=poison and effective_force,
                    poison_score=poison_score,
                )
            except (FlowForgeError, ValueError, TypeError) as exc:
                skipped.append(
                    ReplaySkip(
                        entry_id=entry.entry_id,
                        reason=ReplaySkipReason.INVALID_ENVELOPE,
                        detail=str(exc),
                        poison_score=poison_score,
                    )
                )
                continue
            if item.task_id in seen_task_ids:
                skipped.append(
                    ReplaySkip(
                        entry_id=entry.entry_id,
                        reason=ReplaySkipReason.DUPLICATE_TASK_ID,
                        detail=f"task ID {item.task_id!r} already scheduled",
                        poison_score=poison_score,
                    )
                )
                continue
            seen_task_ids.add(item.task_id)
            items.append(item)

        return ReplayPlan(
            plan_id=resolved_plan_id,
            created_at=now,
            dry_run=effective_dry_run,
            items=tuple(items),
            skipped=tuple(skipped),
            total_entries=len(materialized),
            max_batch_size=batch_limit,
            rate_limit_per_second=self._rate_limit,
            min_interval_seconds=self._min_interval,
            force_poison=effective_force,
            skip_poison=self._skip_poison,
        )

    def plan_selected(
        self,
        store: DeadLetterStore,
        entry_ids: Iterable[str],
        **kwargs: Any,
    ) -> ReplayPlan:
        """Look up *entry_ids* in *store* and plan the entries that exist."""

        entries: list[DeadLetterEntry] = []
        for entry_id in entry_ids:
            entry = store.get(entry_id)
            if entry is not None:
                entries.append(entry)
        return self.plan(entries, **kwargs)


class ReplayOutcomeStatus(StrEnum):
    """Outcome of executing one replay plan item."""

    ENQUEUED = "enqueued"
    FAILED = "failed"
    SKIPPED = "skipped"
    DRY_RUN = "dry_run"


@dataclass(frozen=True, slots=True)
class ReplayOutcome:
    """Per-entry execution outcome recorded by :class:`ReplayExecutor`."""

    entry_id: str
    task_id: str
    sequence: int
    status: ReplayOutcomeStatus
    scheduled_at: datetime
    enqueued_at: datetime | None = None
    error_type: str | None = None
    error_message: str | None = None
    error_code: str | None = None

    @property
    def succeeded(self) -> bool:
        """Whether the item was enqueued."""

        return self.status is ReplayOutcomeStatus.ENQUEUED

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation."""

        return {
            "entry_id": self.entry_id,
            "task_id": self.task_id,
            "sequence": self.sequence,
            "status": str(self.status),
            "scheduled_at": _format_datetime(self.scheduled_at),
            "enqueued_at": _format_datetime(self.enqueued_at),
            "error_type": self.error_type,
            "error_message": self.error_message,
            "error_code": self.error_code,
        }


@dataclass(frozen=True, slots=True)
class ReplayExecutionReport:
    """Aggregate report for one :meth:`ReplayExecutor.execute` call."""

    plan_id: str
    started_at: datetime
    finished_at: datetime
    dry_run: bool
    outcomes: tuple[ReplayOutcome, ...]
    skipped_entries: tuple[ReplaySkip, ...] = ()
    stopped_early: bool = False

    @property
    def total(self) -> int:
        """Total number of scheduled items considered by the executor."""

        return len(self.outcomes)

    @property
    def enqueued_count(self) -> int:
        """Number of items successfully passed to the enqueue callable."""

        return sum(
            1 for outcome in self.outcomes if outcome.status is ReplayOutcomeStatus.ENQUEUED
        )

    @property
    def failed_count(self) -> int:
        """Number of items whose enqueue call raised."""

        return sum(
            1 for outcome in self.outcomes if outcome.status is ReplayOutcomeStatus.FAILED
        )

    @property
    def not_attempted_count(self) -> int:
        """Number of items skipped because execution stopped early."""

        return sum(
            1 for outcome in self.outcomes if outcome.status is ReplayOutcomeStatus.SKIPPED
        )

    @property
    def dry_run_count(self) -> int:
        """Number of items reported without enqueueing during a dry run."""

        return sum(
            1 for outcome in self.outcomes if outcome.status is ReplayOutcomeStatus.DRY_RUN
        )

    @property
    def plan_skipped_count(self) -> int:
        """Number of entries excluded while planning."""

        return len(self.skipped_entries)

    @property
    def partial_failure(self) -> bool:
        """Whether some items failed after others succeeded or were skipped."""

        return self.failed_count > 0 and (
            self.enqueued_count > 0 or self.not_attempted_count > 0
        )

    @property
    def all_enqueued(self) -> bool:
        """Whether every scheduled item was enqueued without failure."""

        return (
            not self.dry_run
            and self.failed_count == 0
            and self.not_attempted_count == 0
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible report."""

        return {
            "plan_id": self.plan_id,
            "started_at": _format_datetime(self.started_at),
            "finished_at": _format_datetime(self.finished_at),
            "dry_run": self.dry_run,
            "stopped_early": self.stopped_early,
            "total": self.total,
            "enqueued_count": self.enqueued_count,
            "failed_count": self.failed_count,
            "not_attempted_count": self.not_attempted_count,
            "dry_run_count": self.dry_run_count,
            "plan_skipped_count": self.plan_skipped_count,
            "partial_failure": self.partial_failure,
            "all_enqueued": self.all_enqueued,
            "outcomes": [outcome.to_dict() for outcome in self.outcomes],
            "skipped_entries": [skip.to_dict() for skip in self.skipped_entries],
        }


class ReplayExecutor:
    """Apply a :class:`ReplayPlan` through an injected enqueue callable."""

    def __init__(
        self,
        *,
        clock: object | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        self._clock = _resolve_datetime_clock(clock)
        if sleeper is not None and not callable(sleeper):
            raise ExecutionValidationError("sleeper must be callable or None")
        self._sleeper = sleeper or time.sleep

    def execute(
        self,
        plan: ReplayPlan,
        enqueue: ReplayEnqueue,
        *,
        stop_on_error: bool = False,
        respect_schedule: bool = False,
    ) -> ReplayExecutionReport:
        """Apply *plan* by calling ``enqueue(envelope_snapshot)`` per item.

        Each enqueue call receives a deep copy of the replay envelope snapshot
        (a JSON dictionary). Failures are recorded per entry and execution
        continues unless ``stop_on_error`` is true, in which case remaining
        items receive a ``SKIPPED`` outcome. Dry-run plans never invoke
        *enqueue* and instead record ``DRY_RUN`` outcomes.
        """

        if not isinstance(plan, ReplayPlan):
            raise ExecutionValidationError("plan must be a ReplayPlan")
        if not callable(enqueue):
            raise ExecutionValidationError("enqueue must be callable")
        if not isinstance(stop_on_error, bool):
            raise ExecutionValidationError("stop_on_error must be a boolean")
        if not isinstance(respect_schedule, bool):
            raise ExecutionValidationError("respect_schedule must be a boolean")

        started_at = self._clock()
        outcomes: list[ReplayOutcome] = []
        if plan.dry_run:
            for item in plan.items:
                outcomes.append(
                    ReplayOutcome(
                        entry_id=item.entry_id,
                        task_id=item.task_id,
                        sequence=item.sequence,
                        status=ReplayOutcomeStatus.DRY_RUN,
                        scheduled_at=item.scheduled_at,
                    )
                )
            finished_at = self._clock()
            return ReplayExecutionReport(
                plan_id=plan.plan_id,
                started_at=started_at,
                finished_at=finished_at,
                dry_run=True,
                outcomes=tuple(outcomes),
                skipped_entries=plan.skipped,
            )

        stopped = False
        previous_scheduled = plan.created_at
        for item in plan.items:
            if stopped:
                outcomes.append(
                    ReplayOutcome(
                        entry_id=item.entry_id,
                        task_id=item.task_id,
                        sequence=item.sequence,
                        status=ReplayOutcomeStatus.SKIPPED,
                        scheduled_at=item.scheduled_at,
                        error_type="ExecutionStopped",
                        error_message="execution stopped after an earlier failure",
                    )
                )
                continue
            if respect_schedule:
                delay = max(
                    0.0,
                    (item.scheduled_at - previous_scheduled).total_seconds(),
                )
                if delay > 0.0:
                    self._sleeper(delay)
                previous_scheduled = item.scheduled_at
            try:
                enqueue(copy.deepcopy(item.envelope))
            except Exception as exc:
                error_code = getattr(exc, "code", None)
                outcomes.append(
                    ReplayOutcome(
                        entry_id=item.entry_id,
                        task_id=item.task_id,
                        sequence=item.sequence,
                        status=ReplayOutcomeStatus.FAILED,
                        scheduled_at=item.scheduled_at,
                        error_type=type(exc).__name__,
                        error_message=str(exc) or type(exc).__name__,
                        error_code=error_code if isinstance(error_code, str) else None,
                    )
                )
                if stop_on_error:
                    stopped = True
            else:
                outcomes.append(
                    ReplayOutcome(
                        entry_id=item.entry_id,
                        task_id=item.task_id,
                        sequence=item.sequence,
                        status=ReplayOutcomeStatus.ENQUEUED,
                        scheduled_at=item.scheduled_at,
                        enqueued_at=self._clock(),
                    )
                )
        finished_at = self._clock()
        return ReplayExecutionReport(
            plan_id=plan.plan_id,
            started_at=started_at,
            finished_at=finished_at,
            dry_run=False,
            outcomes=tuple(outcomes),
            skipped_entries=plan.skipped,
            stopped_early=stopped,
        )


__all__ = [
    "DEFAULT_POISON_SCORE_THRESHOLD",
    "DeadLetterEntry",
    "DeadLetterStore",
    "DeadLetterStoreStats",
    "FailureRecord",
    "InMemoryDeadLetterStore",
    "PoisonAssessment",
    "PoisonDetector",
    "PoisonKind",
    "ReplayEnqueue",
    "ReplayExecutionReport",
    "ReplayExecutor",
    "ReplayItem",
    "ReplayOutcome",
    "ReplayOutcomeStatus",
    "ReplayPlan",
    "ReplayPlanner",
    "ReplaySkip",
    "ReplaySkipReason",
    "fingerprint_error",
    "fingerprint_exception",
    "normalize_error_message",
]

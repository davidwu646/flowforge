"""Redis Streams task queue adapter using an injected duck-typed client."""

from __future__ import annotations

import hashlib
import importlib
import json
import math
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any

from .errors import (
    DeadLetterNotFoundError,
    QueueBackendError,
    QueueError,
    QueueValidationError,
)
from .models import (
    DEFAULT_BASE_BACKOFF,
    DEFAULT_CONSUMER_GROUP,
    DEFAULT_IDEMPOTENCY_WINDOW,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_BACKOFF,
    DEFAULT_REDIS_STREAM,
    DEFAULT_VISIBILITY_TIMEOUT,
    MAX_ERROR_LENGTH,
    VISIBILITY_TIMEOUT_ERROR,
    ClaimedTask,
    ClockLike,
    DeadLetter,
    Duration,
    EnqueueResult,
    QueueTask,
    _add_duration,
    _clone_task,
    _current_time,
    _normalize_duration,
    _normalize_error,
    _normalize_priority,
    _receipt_from,
    _resolve_clock,
    _resolve_task,
    _validate_limit_offset,
    _validate_non_empty_text,
    _validate_optional_consumer,
    _validate_positive_int,
)
from .protocol import RedisStreamsClient

_REQUIRED_CLIENT_METHODS: tuple[str, ...] = (
    "xadd",
    "xgroup_create",
    "xreadgroup",
    "xack",
    "xclaim",
    "xrange",
    "xdel",
    "zadd",
    "zrem",
    "zrangebyscore",
    "zrevrange",
    "set",
    "get",
    "delete",
)
_PROMOTE_BATCH_SIZE: int = 50


@dataclass(frozen=True, slots=True)
class _PendingEntry:
    entry_id: str
    consumer: str | None
    idle_ms: int
    delivery_count: int


@dataclass(frozen=True, slots=True)
class _DecodedTask:
    task: QueueTask
    stored_attempts: int
    created_at: datetime
    available_at: datetime | None
    last_error: str | None


def _to_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return str(value)


def _to_int(value: object, *, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bytes):
        return int(value)
    return int(value)  # type: ignore[arg-type]


def _format_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _parse_utc(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise QueueBackendError(
            "decode_timestamp",
            error_type=type(exc).__name__,
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise QueueBackendError("decode_timestamp", error_type="ValueError")
    return parsed.astimezone(timezone.utc)


def _entry_id_key(entry_id: str) -> tuple[int, int]:
    first, separator, second = entry_id.partition("-")
    try:
        sequence = int(second) if separator else 0
        return int(first), sequence
    except ValueError:
        return 0, 0


def _is_stream_id(entry_id: str) -> bool:
    first, separator, second = entry_id.partition("-")
    return bool(separator) and first.isdigit() and second.isdigit()


def _make_receipt(priority: int, entry_id: str, generation: int) -> str:
    return f"{priority}|{entry_id}|{generation}"


def _parse_receipt(receipt: str) -> tuple[int, str, int] | None:
    parts = receipt.split("|")
    if len(parts) != 3:
        return None
    priority_text, entry_id, generation_text = parts
    if not entry_id or not generation_text:
        return None
    try:
        priority = int(priority_text)
        generation = int(generation_text)
    except ValueError:
        return None
    if generation < 1:
        return None
    return priority, entry_id, generation


def _normalize_stream_entry(
    entry: object,
) -> tuple[str, dict[str, str]]:
    if not isinstance(entry, (list, tuple)) or len(entry) != 2:
        raise QueueBackendError(
            "decode_stream_entry",
            error_type=type(entry).__name__,
        )
    entry_id = _to_text(entry[0])
    raw_fields = entry[1]
    if isinstance(raw_fields, Mapping):
        fields = {_to_text(key): _to_text(value) for key, value in raw_fields.items()}
    elif isinstance(raw_fields, (list, tuple)):
        fields = {}
        iterator = iter(raw_fields)
        for raw_key in iterator:
            try:
                raw_value = next(iterator)
            except StopIteration as exc:
                raise QueueBackendError(
                    "decode_stream_fields",
                    error_type="ValueError",
                ) from exc
            fields[_to_text(raw_key)] = _to_text(raw_value)
    else:
        raise QueueBackendError(
            "decode_stream_fields",
            error_type=type(raw_fields).__name__,
        )
    return entry_id, fields


def _normalize_entries(raw: object) -> list[tuple[str, dict[str, str]]]:
    if not raw:
        return []
    if not isinstance(raw, (list, tuple)):
        raise QueueBackendError(
            "decode_stream_entries",
            error_type=type(raw).__name__,
        )
    try:
        return [_normalize_stream_entry(entry) for entry in raw]
    except QueueBackendError:
        raise
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        raise QueueBackendError(
            "decode_stream_entries",
            error_type=type(exc).__name__,
        ) from exc


def _normalize_xreadgroup(raw: object) -> list[tuple[str, dict[str, str]]]:
    if not raw:
        return []
    if isinstance(raw, Mapping):
        groups: list[tuple[object, object]] = list(raw.items())
    elif isinstance(raw, (list, tuple)):
        groups = []
        for group in raw:
            if not isinstance(group, (list, tuple)) or len(group) != 2:
                raise QueueBackendError(
                    "decode_stream_groups",
                    error_type=type(group).__name__,
                )
            groups.append((group[0], group[1]))
    else:
        raise QueueBackendError(
            "decode_stream_groups",
            error_type=type(raw).__name__,
        )
    entries: list[tuple[str, dict[str, str]]] = []
    for _, group_entries in groups:
        entries.extend(_normalize_entries(group_entries))
    return entries


def _normalize_xpending(raw: object) -> list[_PendingEntry]:
    if not raw:
        return []
    if not isinstance(raw, (list, tuple)):
        raise QueueBackendError(
            "decode_pending_entries",
            error_type=type(raw).__name__,
        )
    entries: list[_PendingEntry] = []
    for item in raw:
        try:
            if isinstance(item, Mapping):
                normalized = {_to_text(key): value for key, value in item.items()}
                entry_id = _to_text(
                    normalized.get("id", normalized.get("message_id"))
                )
                consumer_raw = normalized.get("consumer")
                consumer = (
                    None if consumer_raw is None else _to_text(consumer_raw)
                )
                idle_ms = _to_int(
                    normalized.get(
                        "idle",
                        normalized.get("time_since_delivered", 0),
                    )
                )
                delivery_count = _to_int(
                    normalized.get(
                        "delivery_count",
                        normalized.get(
                            "delivery",
                            normalized.get("times_delivered", 1),
                        ),
                    ),
                    default=1,
                )
            elif isinstance(item, (list, tuple)) and len(item) >= 4:
                entry_id = _to_text(item[0])
                consumer = (
                    None if item[1] is None else _to_text(item[1])
                )
                idle_ms = _to_int(item[2])
                delivery_count = _to_int(item[3], default=1)
            else:
                raise QueueBackendError(
                    "decode_pending_entry",
                    error_type=type(item).__name__,
                )
        except QueueBackendError:
            raise
        except (TypeError, ValueError, UnicodeDecodeError) as exc:
            raise QueueBackendError(
                "decode_pending_entry",
                error_type=type(exc).__name__,
            ) from exc
        if not entry_id:
            raise QueueBackendError(
                "decode_pending_entry",
                error_type="ValueError",
            )
        entries.append(
            _PendingEntry(
                entry_id=entry_id,
                consumer=consumer,
                idle_ms=max(0, idle_ms),
                delivery_count=max(1, delivery_count),
            )
        )
    return entries


def _backoff_seconds(
    attempts: int,
    *,
    base_backoff: float,
    max_backoff: float,
) -> float:
    exponent = min(max(0, attempts - 1), 30)
    return min(max_backoff, base_backoff * (2**exponent))


class RedisStreamsQueue:
    """Redis Streams implementation of :class:`TaskQueue`.

    The adapter receives a duck-typed Redis client (typically ``redis.Redis``)
    and never imports the ``redis`` package at module import time. It uses:

    * consumer groups (``XGROUP CREATE``/``XREADGROUP``/``XACK``/``XPENDING``
      and ``XCLAIM``) for reliable delivery and visibility-timeout recovery,
    * one stream per priority level plus a sorted-set index for exact
      high-priority-first ordering,
    * a sorted set for delayed tasks,
    * ``SET NX PX`` keys for idempotency-window deduplication,
    * a dedicated dead-letter stream for exhausted tasks.

    Redis entries store the task envelope as flat string fields. Entry IDs
    (or the dead-letter stream entry ID for dead letters) are exposed through
    opaque receipts and letter IDs; receipts encode the priority stream so
    ``ack``/``nack`` need no process-local state and work across workers.
    """

    def __init__(
        self,
        client: RedisStreamsClient,
        *,
        stream: str = DEFAULT_REDIS_STREAM,
        group: str = DEFAULT_CONSUMER_GROUP,
        consumer: str | None = None,
        clock: ClockLike | None = None,
        visibility_timeout: Duration = DEFAULT_VISIBILITY_TIMEOUT,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        idempotency_window: Duration = DEFAULT_IDEMPOTENCY_WINDOW,
        base_backoff: Duration = DEFAULT_BASE_BACKOFF,
        max_backoff: Duration = DEFAULT_MAX_BACKOFF,
        max_stream_length: int | None = None,
    ) -> None:
        missing = [
            name
            for name in _REQUIRED_CLIENT_METHODS
            if not callable(getattr(client, name, None))
        ]
        if not (
            callable(getattr(client, "xpending_range", None))
            or callable(getattr(client, "xpending", None))
        ):
            missing.append("xpending_range")
        if missing:
            raise QueueValidationError(
                "redis client is missing required queue commands",
                details={"missing": missing},
            )

        self._client = client
        self._xpending_fn: Callable[..., Any] = (
            client.xpending_range
            if callable(getattr(client, "xpending_range", None))
            else client.xpending  # type: ignore[attr-defined]
        )
        self._stream = _validate_non_empty_text(
            stream,
            field_name="stream",
            owner="RedisStreamsQueue",
        )
        self._group = _validate_non_empty_text(
            group,
            field_name="group",
            owner="RedisStreamsQueue",
        )
        self._consumer = (
            f"worker-{uuid.uuid4().hex[:12]}"
            if consumer is None
            else _validate_non_empty_text(
                consumer,
                field_name="consumer",
                owner="RedisStreamsQueue",
            )
        )
        self._visibility_timeout = _normalize_duration(
            visibility_timeout,
            field_name="visibility_timeout",
            allow_zero=False,
        )
        self._max_attempts = _validate_positive_int(
            max_attempts,
            field_name="max_attempts",
        )
        self._idempotency_window = _normalize_duration(
            idempotency_window,
            field_name="idempotency_window",
            allow_zero=True,
        )
        self._base_backoff = _normalize_duration(
            base_backoff,
            field_name="base_backoff",
            allow_zero=True,
        )
        self._max_backoff = _normalize_duration(
            max_backoff,
            field_name="max_backoff",
            allow_zero=True,
        )
        self._max_stream_length = (
            None
            if max_stream_length is None
            else _validate_positive_int(
                max_stream_length,
                field_name="max_stream_length",
            )
        )
        self._clock = _resolve_clock(clock)
        self._priorities_key = f"{self._stream}:priorities"
        self._delayed_key = f"{self._stream}:delayed"
        self._dead_stream = f"{self._stream}:dead"
        self._seen_prefix = f"{self._stream}:seen:"
        self._ensured_streams: set[str] = set()
        self._group_lock = Lock()

    @property
    def stream(self) -> str:
        return self._stream

    @property
    def group(self) -> str:
        return self._group

    @property
    def consumer(self) -> str:
        return self._consumer

    @property
    def max_attempts(self) -> int:
        return self._max_attempts

    @property
    def visibility_timeout(self) -> timedelta:
        return timedelta(seconds=self._visibility_timeout)

    @property
    def idempotency_window(self) -> timedelta:
        return timedelta(seconds=self._idempotency_window)

    @property
    def base_backoff(self) -> timedelta:
        return timedelta(seconds=self._base_backoff)

    @property
    def max_backoff(self) -> timedelta:
        return timedelta(seconds=self._max_backoff)

    def enqueue(
        self,
        task: QueueTask,
        *,
        delay: Duration = 0.0,
    ) -> EnqueueResult:
        """Append a task via ``XADD`` (or schedule it in the delayed ZSET)."""

        if not isinstance(task, QueueTask):
            raise QueueValidationError(
                "enqueue expects a QueueTask",
                details={"field": "task", "value_type": type(task).__name__},
            )
        delay_seconds = _normalize_duration(
            delay,
            field_name="delay",
            allow_zero=True,
        )
        resolved = _resolve_task(task, self._max_attempts)
        now = self._now()
        available_at = _add_duration(
            now,
            delay_seconds,
            field_name="delay",
        )
        fields = self._serialize_task_state(
            resolved,
            attempts=0,
            created_at=now,
            available_at=available_at,
            last_error=None,
        )
        seen_key: str | None = None
        if resolved.idempotency_key is not None and self._idempotency_window > 0:
            seen_key = self._seen_key(resolved.idempotency_key)
            px_ms = max(1, math.ceil(self._idempotency_window * 1000))
            existing = self._claim_idempotency(seen_key, fields, px_ms, now)
            if existing is not None:
                return EnqueueResult(
                    task=_clone_task(existing),
                    duplicate=True,
                )
        try:
            if delay_seconds > 0:
                self._enqueue_delayed_fields(fields, available_at=available_at)
            else:
                self._enqueue_ready_fields(resolved.priority, fields)
        except QueueError:
            if seen_key is not None:
                try:
                    self._delete(seen_key)
                except QueueError:
                    pass
            raise
        return EnqueueResult(task=_clone_task(resolved), duplicate=False)

    def claim(
        self,
        *,
        limit: int = 1,
        visibility_timeout: Duration | None = None,
        consumer: str | None = None,
    ) -> list[ClaimedTask]:
        """Claim timed-out pending entries first, then new stream entries."""

        normalized_limit = _validate_positive_int(limit, field_name="limit")
        timeout_seconds = (
            self._visibility_timeout
            if visibility_timeout is None
            else _normalize_duration(
                visibility_timeout,
                field_name="visibility_timeout",
                allow_zero=False,
            )
        )
        timeout_ms = max(1, math.ceil(timeout_seconds * 1000))
        effective_consumer = (
            self._consumer
            if consumer is None
            else _validate_optional_consumer(consumer)
        )
        assert effective_consumer is not None
        now = self._now()
        _add_duration(
            now,
            timeout_seconds,
            field_name="visibility_timeout",
        )
        now_ms = int(now.timestamp() * 1000)

        self._promote_delayed(
            now,
            now_ms=now_ms,
            batch_limit=max(normalized_limit, 50),
        )

        priorities: list[int] = []
        for raw_priority in self._zrevrange(self._priorities_key, 0, -1):
            try:
                priorities.append(int(raw_priority))
            except ValueError:
                continue

        claimed: list[ClaimedTask] = []
        for priority in priorities:
            if len(claimed) >= normalized_limit:
                break
            stream_key = self._ready_stream(priority)
            self._ensure_group(stream_key)
            remaining = normalized_limit - len(claimed)
            stale = self._pending_stale(stream_key, timeout_ms, remaining)
            if stale:
                claimed.extend(
                    self._reclaim(
                        stream_key,
                        priority=priority,
                        stale=stale,
                        consumer=effective_consumer,
                        timeout_seconds=timeout_seconds,
                        timeout_ms=timeout_ms,
                        now=now,
                    )
                )

        if len(claimed) >= normalized_limit:
            return claimed

        for priority in priorities:
            if len(claimed) >= normalized_limit:
                break
            stream_key = self._ready_stream(priority)
            self._ensure_group(stream_key)

            remaining = normalized_limit - len(claimed)
            raw_read = self._call(
                "xreadgroup",
                self._client.xreadgroup,
                self._group,
                effective_consumer,
                {stream_key: ">"},
                count=remaining,
            )
            for entry_id, fields in _normalize_xreadgroup(raw_read):
                if len(claimed) >= normalized_limit:
                    break
                try:
                    decoded = self._decode_fields(
                        fields,
                        default_created_at=now,
                        default_max_attempts=self._max_attempts,
                    )
                except QueueBackendError:
                    self._dead_letter_corrupt(now, "corrupt queued task")
                    self._xack_quiet(stream_key, entry_id)
                    continue
                attempt = decoded.stored_attempts + 1
                max_attempts = (
                    decoded.task.max_attempts
                    if decoded.task.max_attempts is not None
                    else self._max_attempts
                )
                if attempt > max_attempts:
                    self._record_dead_letter(
                        decoded,
                        attempts=max(1, decoded.stored_attempts),
                        last_error=decoded.last_error,
                        now=now,
                    )
                    self._xack_quiet(stream_key, entry_id)
                    continue
                claimed.append(
                    self._build_claim(
                        decoded,
                        priority=priority,
                        entry_id=entry_id,
                        attempt=attempt,
                        generation=1,
                        consumer=effective_consumer,
                        timeout_seconds=timeout_seconds,
                        now=now,
                    )
                )
        return claimed

    def dequeue(
        self,
        *,
        visibility_timeout: Duration | None = None,
        consumer: str | None = None,
    ) -> ClaimedTask | None:
        """Claim the single next available task, or return ``None``."""

        claimed = self.claim(
            limit=1,
            visibility_timeout=visibility_timeout,
            consumer=consumer,
        )
        return claimed[0] if claimed else None

    def ack(self, target: ClaimedTask | str) -> bool:
        """Acknowledge an entry through ``XACK``."""

        receipt = _receipt_from(target)
        parsed = _parse_receipt(receipt)
        if parsed is None:
            return False
        priority, entry_id, generation = parsed
        stream_key = self._ready_stream(priority)
        pending_raw = self._xpending_quiet(
            stream_key,
            entry_id,
            entry_id,
            1,
        )
        if pending_raw is None:
            return False
        pending = _normalize_xpending(pending_raw)
        if not pending or pending[0].delivery_count != generation:
            return False
        return self._xack_quiet(stream_key, entry_id)

    def nack(
        self,
        target: ClaimedTask | str,
        *,
        error: str | None = None,
        delay: Duration | None = None,
    ) -> bool:
        """Requeue with backoff or dead-letter through the dead stream."""

        receipt = _receipt_from(target)
        parsed = _parse_receipt(receipt)
        if parsed is None:
            return False
        priority, entry_id, generation = parsed
        error_text = _normalize_error(error)
        explicit_delay = (
            None
            if delay is None
            else _normalize_duration(delay, field_name="delay", allow_zero=True)
        )
        stream_key = self._ready_stream(priority)
        pending_raw = self._xpending_quiet(
            stream_key,
            entry_id,
            entry_id,
            1,
        )
        if pending_raw is None:
            return False
        pending = _normalize_xpending(pending_raw)
        if not pending or pending[0].delivery_count != generation:
            return False
        delivery_count = pending[0].delivery_count

        now = self._now()
        raw_entries = _normalize_entries(
            self._call(
                "xrange",
                self._client.xrange,
                stream_key,
                entry_id,
                entry_id,
                count=1,
            )
        )
        if not raw_entries:
            return False
        _, fields = raw_entries[0]
        decoded = self._decode_fields(
            fields,
            default_created_at=now,
            default_max_attempts=self._max_attempts,
        )
        attempt = decoded.stored_attempts + delivery_count
        max_attempts = (
            decoded.task.max_attempts
            if decoded.task.max_attempts is not None
            else self._max_attempts
        )
        effective_error = (
            error_text if error_text is not None else decoded.last_error
        )
        if attempt >= max_attempts:
            self._record_dead_letter(
                decoded,
                attempts=attempt,
                last_error=effective_error,
                now=now,
            )
            self._xack_quiet(stream_key, entry_id)
            return True

        retry_delay = (
            explicit_delay
            if explicit_delay is not None
            else _backoff_seconds(
                attempt,
                base_backoff=self._base_backoff,
                max_backoff=self._max_backoff,
            )
        )
        available_at = _add_duration(
            now,
            retry_delay,
            field_name="delay",
        )
        requeue_fields = self._serialize_task_state(
            decoded.task,
            attempts=attempt,
            created_at=decoded.created_at,
            available_at=available_at,
            last_error=effective_error,
        )
        if retry_delay > 0:
            self._enqueue_delayed_fields(requeue_fields, available_at=available_at)
        else:
            self._enqueue_ready_fields(priority, requeue_fields)
        self._xack_quiet(stream_key, entry_id)
        return True

    def dead_letters(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[DeadLetter]:
        """Read a page from the dedicated dead-letter stream."""

        normalized_limit, normalized_offset = _validate_limit_offset(limit, offset)
        raw = self._call(
            "xrange",
            self._client.xrange,
            self._dead_stream,
            "-",
            "+",
            count=normalized_limit + normalized_offset,
        )
        entries = _normalize_entries(raw)
        selected = entries[
            normalized_offset : normalized_offset + normalized_limit
        ]
        return [
            self._decode_dead_letter(fields, entry_id)
            for entry_id, fields in selected
        ]

    def redeliver(
        self,
        letter_id: str,
        *,
        priority: int | None = None,
        delay: Duration = 0.0,
    ) -> QueueTask:
        """Move a dead-letter stream entry back into the queue."""

        normalized_letter_id = _validate_non_empty_text(
            letter_id,
            field_name="letter_id",
            owner="queue",
        )
        if not _is_stream_id(normalized_letter_id):
            raise DeadLetterNotFoundError(normalized_letter_id)
        normalized_priority = (
            None
            if priority is None
            else _normalize_priority(priority, field_name="priority")
        )
        delay_seconds = _normalize_duration(
            delay,
            field_name="delay",
            allow_zero=True,
        )
        raw = self._call(
            "xrange",
            self._client.xrange,
            self._dead_stream,
            normalized_letter_id,
            normalized_letter_id,
            count=1,
        )
        entries = _normalize_entries(raw)
        if not entries:
            raise DeadLetterNotFoundError(normalized_letter_id)
        entry_id, fields = entries[0]
        letter = self._decode_dead_letter(fields, entry_id)
        now = self._now()
        new_priority = (
            letter.task.priority
            if normalized_priority is None
            else normalized_priority
        )
        new_task = _clone_task(
            QueueTask(
                task_id=letter.task.task_id,
                payload=letter.task.payload,
                priority=new_priority,
                max_attempts=(
                    letter.task.max_attempts
                    if letter.task.max_attempts is not None
                    else self._max_attempts
                ),
                idempotency_key=letter.task.idempotency_key,
                headers=letter.task.headers,
            )
        )
        available_at = _add_duration(
            now,
            delay_seconds,
            field_name="delay",
        )
        requeue_fields = self._serialize_task_state(
            new_task,
            attempts=0,
            created_at=now,
            available_at=available_at,
            last_error=None,
        )
        if delay_seconds > 0:
            self._enqueue_delayed_fields(requeue_fields, available_at=available_at)
        else:
            self._enqueue_ready_fields(new_priority, requeue_fields)
        self._call("xdel", self._client.xdel, self._dead_stream, normalized_letter_id)
        return _clone_task(new_task)

    def _now(self) -> datetime:
        return _current_time(self._clock)

    def _ready_stream(self, priority: int) -> str:
        return f"{self._stream}:p:{priority}"

    def _seen_key(self, idempotency_key: str) -> str:
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
        return f"{self._seen_prefix}{digest}"

    def _call(
        self,
        operation: str,
        func: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        try:
            return func(*args, **kwargs)
        except QueueError:
            raise
        except Exception as exc:
            raise QueueBackendError(
                operation,
                error_type=type(exc).__name__,
            ) from exc

    def _ensure_group(self, stream_key: str) -> None:
        with self._group_lock:
            if stream_key in self._ensured_streams:
                return
            try:
                self._client.xgroup_create(
                    stream_key,
                    self._group,
                    id="0",
                    mkstream=True,
                )
            except Exception as exc:
                if "BUSYGROUP" not in str(exc).upper():
                    raise QueueBackendError(
                        "xgroup_create",
                        error_type=type(exc).__name__,
                    ) from exc
            self._ensured_streams.add(stream_key)

    def _encode_envelope(self, fields: Mapping[str, str]) -> str:
        try:
            return json.dumps(
                dict(fields),
                separators=(",", ":"),
                sort_keys=True,
                ensure_ascii=False,
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise QueueValidationError(
                "queue envelope is not JSON-serializable",
                details={"field": "task"},
            ) from exc

    def _decode_envelope(self, raw: str) -> dict[str, str]:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise QueueBackendError(
                "decode_envelope",
                error_type=type(exc).__name__,
            ) from exc
        if not isinstance(parsed, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in parsed.items()
        ):
            raise QueueBackendError("decode_envelope", error_type="ValueError")
        return parsed

    def _serialize_task_state(
        self,
        task: QueueTask,
        *,
        attempts: int,
        created_at: datetime,
        available_at: datetime,
        last_error: str | None,
    ) -> dict[str, str]:
        max_attempts = (
            task.max_attempts
            if task.max_attempts is not None
            else self._max_attempts
        )
        try:
            payload_json = json.dumps(
                dict(task.payload),
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
            headers_json = json.dumps(
                dict(task.headers),
                separators=(",", ":"),
                ensure_ascii=False,
            )
        except (TypeError, ValueError) as exc:
            raise QueueValidationError(
                "QueueTask payload or headers are not JSON-serializable",
                details={"field": "payload"},
            ) from exc
        return {
            "task_id": task.task_id,
            "payload": payload_json,
            "priority": str(task.priority),
            "max_attempts": str(max_attempts),
            "attempts": str(attempts),
            "idempotency_key": task.idempotency_key or "",
            "headers": headers_json,
            "created_at": _format_utc(created_at),
            "available_at": _format_utc(available_at),
            "last_error": last_error or "",
        }

    def _serialize_dead_letter(
        self,
        task: QueueTask,
        *,
        attempts: int,
        created_at: datetime,
        failed_at: datetime,
        last_error: str | None,
    ) -> dict[str, str]:
        fields = self._serialize_task_state(
            task,
            attempts=attempts,
            created_at=created_at,
            available_at=failed_at,
            last_error=last_error,
        )
        fields["attempts"] = str(attempts)
        fields["failed_at"] = _format_utc(failed_at)
        return fields

    def _decode_fields(
        self,
        fields: Mapping[str, str],
        *,
        default_created_at: datetime,
        default_max_attempts: int,
    ) -> _DecodedTask:
        try:
            task_id = fields.get("task_id", "")
            if not task_id:
                raise ValueError("missing task_id")
            payload_raw = fields.get("payload", "{}")
            payload = json.loads(payload_raw)
            if not isinstance(payload, dict):
                raise ValueError("payload must be an object")
            priority = int(fields.get("priority", "0"))
            max_attempts_raw = fields.get("max_attempts")
            max_attempts = (
                default_max_attempts
                if max_attempts_raw in (None, "")
                else int(max_attempts_raw)
            )
            stored_attempts = int(fields.get("attempts", "0"))
            if stored_attempts < 0 or max_attempts < 1:
                raise ValueError("invalid attempt counters")
            idempotency_key = fields.get("idempotency_key") or None
            headers_raw = fields.get("headers", "{}")
            headers = json.loads(headers_raw) if headers_raw else {}
            if not isinstance(headers, dict) or not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in headers.items()
            ):
                raise ValueError("headers must be a string mapping")
            created_raw = fields.get("created_at")
            created_at = (
                _parse_utc(created_raw)
                if created_raw
                else default_created_at
            )
            available_raw = fields.get("available_at")
            available_at = _parse_utc(available_raw) if available_raw else None
            last_error_raw = fields.get("last_error") or None
            last_error = (
                last_error_raw[:MAX_ERROR_LENGTH]
                if last_error_raw
                else None
            )
            task = QueueTask(
                task_id=task_id,
                payload=payload,
                priority=priority,
                max_attempts=max_attempts,
                idempotency_key=idempotency_key,
                headers=headers,
            )
        except QueueValidationError as exc:
            raise QueueBackendError(
                "decode_message",
                error_type=type(exc).__name__,
            ) from exc
        except QueueBackendError:
            raise
        except (TypeError, ValueError, KeyError) as exc:
            raise QueueBackendError(
                "decode_message",
                error_type=type(exc).__name__,
            ) from exc
        return _DecodedTask(
            task=task,
            stored_attempts=stored_attempts,
            created_at=created_at,
            available_at=available_at,
            last_error=last_error,
        )

    def _decode_dead_letter(
        self,
        fields: Mapping[str, str],
        entry_id: str,
    ) -> DeadLetter:
        decoded = self._decode_fields(
            fields,
            default_created_at=self._now(),
            default_max_attempts=self._max_attempts,
        )
        try:
            attempts = int(fields.get("attempts", "1"))
            failed_raw = fields.get("failed_at") or fields.get("created_at")
            failed_at = (
                _parse_utc(failed_raw)
                if failed_raw
                else decoded.created_at
            )
        except QueueBackendError:
            raise
        except (TypeError, ValueError) as exc:
            raise QueueBackendError(
                "decode_dead_letter",
                error_type=type(exc).__name__,
            ) from exc
        return DeadLetter(
            letter_id=entry_id,
            task=_clone_task(decoded.task),
            attempts=max(1, attempts),
            failed_at=failed_at,
            last_error=decoded.last_error,
        )

    def _xadd(self, stream_key: str, fields: Mapping[str, str]) -> str:
        kwargs: dict[str, Any] = {"id": "*"}
        if self._max_stream_length is not None:
            kwargs["maxlen"] = self._max_stream_length
            kwargs["approximate"] = True
        raw_id = self._call(
            "xadd",
            self._client.xadd,
            stream_key,
            dict(fields),
            **kwargs,
        )
        return _to_text(raw_id)

    def _xack_quiet(self, stream_key: str, entry_id: str) -> bool:
        try:
            result = self._client.xack(stream_key, self._group, entry_id)
        except Exception as exc:
            if "NOGROUP" in str(exc).upper():
                return False
            raise QueueBackendError("xack", error_type=type(exc).__name__) from exc
        try:
            return _to_int(result) > 0
        except (TypeError, ValueError) as exc:
            raise QueueBackendError("xack", error_type=type(exc).__name__) from exc

    def _xpending_quiet(
        self,
        stream_key: str,
        start: str,
        end: str,
        count: int,
    ) -> object | None:
        try:
            return self._xpending_fn(
                stream_key,
                self._group,
                start,
                end,
                count,
            )
        except Exception as exc:
            if "NOGROUP" in str(exc).upper():
                return None
            raise QueueBackendError("xpending", error_type=type(exc).__name__) from exc

    def _pending_stale(
        self,
        stream_key: str,
        timeout_ms: int,
        limit: int,
    ) -> list[_PendingEntry]:
        raw = self._call(
            "xpending",
            self._xpending_fn,
            stream_key,
            self._group,
            "-",
            "+",
            limit,
            idle=timeout_ms,
        )
        entries = [
            entry
            for entry in _normalize_xpending(raw)
            if entry.idle_ms >= timeout_ms
        ]
        entries.sort(key=lambda entry: _entry_id_key(entry.entry_id))
        return entries[:limit]

    def _reclaim(
        self,
        stream_key: str,
        *,
        priority: int,
        stale: Sequence[_PendingEntry],
        consumer: str,
        timeout_seconds: float,
        timeout_ms: int,
        now: datetime,
    ) -> list[ClaimedTask]:
        by_delivery: dict[int, list[_PendingEntry]] = {}
        for entry in stale:
            by_delivery.setdefault(entry.delivery_count, []).append(entry)
        claimed: list[ClaimedTask] = []
        for delivery_count, entries in sorted(by_delivery.items()):
            desired_delivery = delivery_count + 1
            entry_ids = [entry.entry_id for entry in entries]
            raw = self._call(
                "xclaim",
                self._client.xclaim,
                stream_key,
                self._group,
                consumer,
                timeout_ms,
                entry_ids,
                retrycount=desired_delivery,
            )
            for entry_id, fields in _normalize_entries(raw):
                try:
                    decoded = self._decode_fields(
                        fields,
                        default_created_at=now,
                        default_max_attempts=self._max_attempts,
                    )
                except QueueBackendError:
                    self._dead_letter_corrupt(now, "corrupt queued task")
                    self._xack_quiet(stream_key, entry_id)
                    continue
                attempt = decoded.stored_attempts + desired_delivery
                max_attempts = (
                    decoded.task.max_attempts
                    if decoded.task.max_attempts is not None
                    else self._max_attempts
                )
                if attempt > max_attempts:
                    self._record_dead_letter(
                        decoded,
                        attempts=max(1, attempt - 1),
                        last_error=VISIBILITY_TIMEOUT_ERROR,
                        now=now,
                    )
                    self._xack_quiet(stream_key, entry_id)
                    continue
                claimed.append(
                    self._build_claim(
                        decoded,
                        priority=priority,
                        entry_id=entry_id,
                        attempt=attempt,
                        generation=desired_delivery,
                        consumer=consumer,
                        timeout_seconds=timeout_seconds,
                        now=now,
                    )
                )
        return claimed

    def _build_claim(
        self,
        decoded: _DecodedTask,
        *,
        priority: int,
        entry_id: str,
        attempt: int,
        generation: int,
        consumer: str,
        timeout_seconds: float,
        now: datetime,
    ) -> ClaimedTask:
        deadline = _add_duration(
            now,
            timeout_seconds,
            field_name="visibility_timeout",
        )
        return ClaimedTask(
            task=_clone_task(decoded.task),
            receipt=_make_receipt(priority, entry_id, generation),
            attempt=attempt,
            claimed_at=now,
            visibility_deadline=deadline,
            consumer=consumer,
        )

    def _zadd(self, key: str, mapping: Mapping[str, float]) -> None:
        self._call("zadd", self._client.zadd, key, dict(mapping))

    def _zrem(self, key: str, member: str) -> int:
        raw = self._call("zrem", self._client.zrem, key, member)
        try:
            return _to_int(raw)
        except (TypeError, ValueError) as exc:
            raise QueueBackendError("zrem", error_type=type(exc).__name__) from exc

    def _zrangebyscore(
        self,
        key: str,
        minimum: float | str,
        maximum: float | str,
        *,
        start: int,
        num: int,
    ) -> list[str]:
        raw = self._call(
            "zrangebyscore",
            self._client.zrangebyscore,
            key,
            minimum,
            maximum,
            start=start,
            num=num,
        )
        if not raw:
            return []
        if not isinstance(raw, (list, tuple)):
            raise QueueBackendError(
                "zrangebyscore",
                error_type=type(raw).__name__,
            )
        try:
            return [_to_text(item) for item in raw]
        except (TypeError, UnicodeDecodeError) as exc:
            raise QueueBackendError(
                "zrangebyscore",
                error_type=type(exc).__name__,
            ) from exc

    def _zrevrange(self, key: str, start: int, end: int) -> list[str]:
        raw = self._call(
            "zrevrange",
            self._client.zrevrange,
            key,
            start,
            end,
        )
        if not raw:
            return []
        if not isinstance(raw, (list, tuple)):
            raise QueueBackendError(
                "zrevrange",
                error_type=type(raw).__name__,
            )
        try:
            return [_to_text(item) for item in raw]
        except (TypeError, UnicodeDecodeError) as exc:
            raise QueueBackendError(
                "zrevrange",
                error_type=type(exc).__name__,
            ) from exc

    def _get(self, key: str) -> str | None:
        raw = self._call("get", self._client.get, key)
        if raw is None:
            return None
        try:
            return _to_text(raw)
        except UnicodeDecodeError as exc:
            raise QueueBackendError("get", error_type=type(exc).__name__) from exc

    def _set_nx_px(self, key: str, value: str, px_ms: int) -> bool:
        result = self._call(
            "set",
            self._client.set,
            key,
            value,
            px=px_ms,
            nx=True,
        )
        return result is not None and result is not False

    def _delete(self, *keys: str) -> None:
        self._call("delete", self._client.delete, *keys)

    def _claim_idempotency(
        self,
        seen_key: str,
        fields: Mapping[str, str],
        px_ms: int,
        now: datetime,
    ) -> QueueTask | None:
        envelope_json = self._encode_envelope(fields)
        for _ in range(2):
            if self._set_nx_px(seen_key, envelope_json, px_ms):
                return None
            existing_raw = self._get(seen_key)
            if existing_raw is None:
                continue
            existing_fields = self._decode_envelope(existing_raw)
            decoded = self._decode_fields(
                existing_fields,
                default_created_at=now,
                default_max_attempts=self._max_attempts,
            )
            return decoded.task
        return None

    def _enqueue_ready_fields(
        self,
        priority: int,
        fields: Mapping[str, str],
    ) -> None:
        self._zadd(self._priorities_key, {str(priority): float(priority)})
        stream_key = self._ready_stream(priority)
        self._ensure_group(stream_key)
        self._xadd(stream_key, fields)

    def _enqueue_delayed_fields(
        self,
        fields: Mapping[str, str],
        *,
        available_at: datetime,
    ) -> None:
        envelope = self._encode_envelope(fields)
        member = f"{uuid.uuid4().hex}|{envelope}"
        score = available_at.timestamp() * 1000.0
        self._zadd(self._delayed_key, {member: score})

    def _decode_delayed_member(
        self,
        member: str,
        now: datetime,
    ) -> tuple[dict[str, str], _DecodedTask]:
        _, separator, envelope = member.partition("|")
        if not separator or not envelope:
            raise QueueBackendError("decode_delayed_member", error_type="ValueError")
        fields = self._decode_envelope(envelope)
        decoded = self._decode_fields(
            fields,
            default_created_at=now,
            default_max_attempts=self._max_attempts,
        )
        return fields, decoded

    def _restore_delayed_member(
        self,
        member: str,
        fields: Mapping[str, str],
    ) -> None:
        available_raw = fields.get("available_at")
        if available_raw:
            score = _parse_utc(available_raw).timestamp() * 1000.0
        else:
            score = self._now().timestamp() * 1000.0
        self._zadd(self._delayed_key, {member: score})

    def _promote_delayed(
        self,
        now: datetime,
        *,
        now_ms: int,
        batch_limit: int,
    ) -> None:
        promoted = 0
        while promoted < batch_limit:
            batch_size = min(_PROMOTE_BATCH_SIZE, batch_limit - promoted)
            members = self._zrangebyscore(
                self._delayed_key,
                "-inf",
                now_ms,
                start=0,
                num=batch_size,
            )
            if not members:
                break
            for member in members:
                try:
                    fields, decoded = self._decode_delayed_member(member, now)
                except QueueBackendError:
                    self._dead_letter_corrupt(now, "corrupt delayed task")
                    if self._zrem(self._delayed_key, member) > 0:
                        promoted += 1
                    continue
                if self._zrem(self._delayed_key, member) <= 0:
                    continue
                try:
                    self._enqueue_ready_fields(decoded.task.priority, fields)
                except QueueBackendError:
                    try:
                        self._restore_delayed_member(member, fields)
                    except QueueBackendError:
                        pass
                    raise
                promoted += 1
            if len(members) < batch_size:
                break

    def _record_dead_letter(
        self,
        decoded: _DecodedTask,
        *,
        attempts: int,
        last_error: str | None,
        now: datetime,
    ) -> None:
        fields = self._serialize_dead_letter(
            decoded.task,
            attempts=max(1, attempts),
            created_at=decoded.created_at,
            failed_at=now,
            last_error=last_error,
        )
        self._xadd(self._dead_stream, fields)

    def _dead_letter_corrupt(self, now: datetime, reason: str) -> None:
        synthetic = QueueTask(
            task_id=f"corrupt-{uuid.uuid4().hex}",
            payload={},
            priority=0,
            max_attempts=1,
        )
        fields = self._serialize_dead_letter(
            synthetic,
            attempts=1,
            created_at=now,
            failed_at=now,
            last_error=reason,
        )
        self._xadd(self._dead_stream, fields)


def redis_streams_queue_from_url(
    url: str,
    *,
    redis_factory: Callable[[str], Any] | None = None,
    **queue_options: Any,
) -> RedisStreamsQueue:
    """Create a :class:`RedisStreamsQueue` from a Redis URL lazily.

    No ``redis`` import occurs at module import time. When ``redis_factory``
    is omitted, ``redis.Redis.from_url`` is imported on demand; deployments
    that do not install the optional ``redis`` extra never import it unless
    this helper is called.
    """

    if not isinstance(url, str) or not url.strip():
        raise QueueValidationError(
            "url must be a non-empty string",
            details={"field": "url", "value_type": type(url).__name__},
        )
    factory = redis_factory
    if factory is None:
        try:
            redis_module = importlib.import_module("redis")
        except ImportError as exc:
            raise QueueBackendError(
                "import_redis",
                error_type=type(exc).__name__,
            ) from exc
        factory = getattr(getattr(redis_module, "Redis", None), "from_url", None)
        if not callable(factory):
            raise QueueBackendError(
                "load_redis_factory",
                error_type="AttributeError",
            )
    try:
        client = factory(url)
    except Exception as exc:
        raise QueueBackendError(
            "create_redis_client",
            error_type=type(exc).__name__,
        ) from exc
    return RedisStreamsQueue(client, **queue_options)


__all__ = [
    "RedisStreamsQueue",
    "redis_streams_queue_from_url",
]

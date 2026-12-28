"""Standard-library tests for the FlowForge task queue package."""

from __future__ import annotations

import json
import math
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, dataclass, field
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any

from flowforge import ValidationError
from flowforge.queue import (
    DEFAULT_CONSUMER_GROUP,
    DEFAULT_REDIS_STREAM,
    MAX_ERROR_LENGTH,
    VISIBILITY_TIMEOUT_ERROR,
    ClaimedTask,
    DeadLetter,
    DeadLetterNotFoundError,
    EnqueueResult,
    InMemoryQueue,
    QueueBackendError,
    QueueError,
    QueueTask,
    QueueValidationError,
    RedisStreamsClient,
    RedisStreamsQueue,
    TaskQueue,
    redis_streams_queue_from_url,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class FixedClock:
    def __init__(self, current: datetime = NOW) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


def make_task(
    task_id: str = "task-1",
    *,
    payload: dict[str, Any] | None = None,
    priority: int = 0,
    max_attempts: int | None = None,
    idempotency_key: str | None = None,
    headers: dict[str, str] | None = None,
) -> QueueTask:
    return QueueTask(
        task_id=task_id,
        payload={} if payload is None else payload,
        priority=priority,
        max_attempts=max_attempts,
        idempotency_key=idempotency_key,
        headers={} if headers is None else headers,
    )


class FakeRedisError(Exception):
    pass


@dataclass
class _FakePending:
    consumer: str
    delivered_at: datetime
    delivery_count: int


@dataclass
class _FakeGroup:
    last_delivered_id: str = "0-0"
    pending: dict[str, _FakePending] = field(default_factory=dict)


def _id_key(entry_id: str) -> tuple[int, int]:
    first, separator, second = entry_id.partition("-")
    return int(first), int(second) if separator else 0


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


class FakeRedis:
    """Small redis-py-like fake covering the queue adapter's command surface."""

    def __init__(self, clock: FixedClock) -> None:
        self.clock = clock
        self.commands: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.failures: dict[str, list[BaseException]] = {}
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.groups: dict[tuple[str, str], _FakeGroup] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.strings: dict[str, str] = {}
        self.expiries: dict[str, datetime] = {}
        self._next_id = 0

    def fail_next(self, command: str, error: BaseException) -> None:
        self.failures.setdefault(command.upper(), []).append(error)

    def command_names(self) -> list[str]:
        return [name for name, _, _ in self.commands]

    def commands_named(
        self,
        name: str,
    ) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
        return [
            (args, kwargs)
            for command, args, kwargs in self.commands
            if command == name.upper()
        ]

    def _record(self, command: str, *args: Any, **kwargs: Any) -> None:
        self.commands.append((command.upper(), args, kwargs))
        failures = self.failures.get(command.upper())
        if failures:
            raise failures.pop(0)

    @staticmethod
    def _out(value: str) -> bytes:
        return value.encode("utf-8")

    def _trim_stream(self, name: str, maxlen: int) -> None:
        stream = self.streams.get(name, [])
        while len(stream) > maxlen:
            protected = {
                entry_id
                for (stream_name, _), group in self.groups.items()
                if stream_name == name
                for entry_id in group.pending
            }
            index = next(
                (
                    position
                    for position, (entry_id, _) in enumerate(stream)
                    if entry_id not in protected
                ),
                None,
            )
            if index is None:
                break
            stream.pop(index)

    def xgroup_create(
        self,
        name: Any,
        groupname: Any,
        id: str = "$",
        mkstream: bool = False,
    ) -> Any:
        stream_name = _text(name)
        group_name = _text(groupname)
        self._record(
            "XGROUP CREATE",
            stream_name,
            group_name,
            id=id,
            mkstream=mkstream,
        )
        key = (stream_name, group_name)
        if key in self.groups:
            raise FakeRedisError("BUSYGROUP Consumer Group name already exists")
        if stream_name not in self.streams:
            if not mkstream:
                raise FakeRedisError(
                    "ERR The XGROUP subcommand requires the key to exist"
                )
            self.streams[stream_name] = []
        if id == "$":
            last_id = (
                self.streams[stream_name][-1][0]
                if self.streams[stream_name]
                else "0-0"
            )
        elif id in ("0", "0-0"):
            last_id = "0-0"
        else:
            last_id = _text(id)
        self.groups[key] = _FakeGroup(last_delivered_id=last_id)
        return True

    def xadd(
        self,
        name: Any,
        fields: dict[Any, Any],
        id: str = "*",
        maxlen: int | None = None,
        approximate: bool = True,
        **kwargs: Any,
    ) -> Any:
        stream_name = _text(name)
        stored_fields = {_text(key): _text(value) for key, value in fields.items()}
        self._record(
            "XADD",
            stream_name,
            stored_fields,
            id=id,
            maxlen=maxlen,
            approximate=approximate,
        )
        self._next_id += 1
        entry_id = f"{self._next_id}-0"
        self.streams.setdefault(stream_name, []).append((entry_id, stored_fields))
        if maxlen is not None:
            self._trim_stream(stream_name, maxlen)
        return self._out(entry_id)

    def xreadgroup(
        self,
        groupname: Any,
        consumername: Any,
        streams: dict[Any, Any],
        count: int | None = None,
        block: int | None = None,
    ) -> Any:
        group_name = _text(groupname)
        consumer_name = _text(consumername)
        requested = {_text(key): _text(value) for key, value in streams.items()}
        self._record(
            "XREADGROUP",
            group_name,
            consumer_name,
            requested,
            count=count,
            block=block,
        )
        result: list[Any] = []
        for stream_name, position in requested.items():
            group = self.groups.get((stream_name, group_name))
            if group is None:
                raise FakeRedisError("NOGROUP No such key or consumer group")
            if position != ">":
                raise FakeRedisError("ERR unsupported XREADGROUP ID in fake")
            candidates = [
                (entry_id, fields)
                for entry_id, fields in self.streams.get(stream_name, [])
                if _id_key(entry_id) > _id_key(group.last_delivered_id)
                and entry_id not in group.pending
            ]
            if count is not None:
                candidates = candidates[:count]
            if not candidates:
                continue
            delivered_at = self.clock.now()
            for entry_id, _ in candidates:
                group.last_delivered_id = entry_id
                group.pending[entry_id] = _FakePending(
                    consumer=consumer_name,
                    delivered_at=delivered_at,
                    delivery_count=1,
                )
            result.append(
                [
                    self._out(stream_name),
                    [
                        (
                            self._out(entry_id),
                            {
                                self._out(key): self._out(value)
                                for key, value in fields.items()
                            },
                        )
                        for entry_id, fields in candidates
                    ],
                ]
            )
        return result or None

    def xack(self, name: Any, groupname: Any, *ids: Any) -> Any:
        stream_name = _text(name)
        group_name = _text(groupname)
        entry_ids = [_text(entry_id) for entry_id in ids]
        self._record("XACK", stream_name, group_name, *entry_ids)
        group = self.groups.get((stream_name, group_name))
        if group is None:
            raise FakeRedisError("NOGROUP No such key or consumer group")
        removed = 0
        for entry_id in entry_ids:
            if group.pending.pop(entry_id, None) is not None:
                removed += 1
        return removed

    def xpending_range(
        self,
        name: Any,
        groupname: Any,
        min: Any,
        max: Any,
        count: int,
        consumername: Any | None = None,
        idle: int | None = None,
    ) -> Any:
        stream_name = _text(name)
        group_name = _text(groupname)
        min_id = _text(min)
        max_id = _text(max)
        consumer = None if consumername is None else _text(consumername)
        self._record(
            "XPENDING",
            stream_name,
            group_name,
            min_id,
            max_id,
            count,
            consumername=consumer,
            idle=idle,
        )
        group = self.groups.get((stream_name, group_name))
        if group is None:
            raise FakeRedisError("NOGROUP No such key or consumer group")
        now = self.clock.now()
        entries: list[dict[str, Any]] = []
        for entry_id, pending in group.pending.items():
            if min_id != "-" and _id_key(entry_id) < _id_key(min_id):
                continue
            if max_id != "+" and _id_key(entry_id) > _id_key(max_id):
                continue
            if consumer is not None and pending.consumer != consumer:
                continue
            idle_ms = int((now - pending.delivered_at).total_seconds() * 1000)
            if idle_ms < 0:
                idle_ms = 0
            if idle is not None and idle_ms < idle:
                continue
            entries.append(
                {
                    "id": self._out(entry_id),
                    "consumer": self._out(pending.consumer),
                    "idle": idle_ms,
                    "delivery_count": pending.delivery_count,
                }
            )
        entries.sort(key=lambda item: _id_key(_text(item["id"])))
        return entries[:count]

    def xpending(
        self,
        name: Any,
        groupname: Any,
        min: Any = "-",
        max: Any = "+",
        count: int = 10,
        consumername: Any | None = None,
        idle: int | None = None,
    ) -> Any:
        return self.xpending_range(
            name,
            groupname,
            min,
            max,
            count,
            consumername=consumername,
            idle=idle,
        )

    def xclaim(
        self,
        name: Any,
        groupname: Any,
        consumername: Any,
        min_idle_time: int,
        message_ids: list[Any],
        idle: int | None = None,
        retrycount: int | None = None,
        force: bool = False,
        justid: bool = False,
    ) -> Any:
        stream_name = _text(name)
        group_name = _text(groupname)
        consumer = _text(consumername)
        entry_ids = [_text(entry_id) for entry_id in message_ids]
        self._record(
            "XCLAIM",
            stream_name,
            group_name,
            consumer,
            min_idle_time,
            entry_ids,
            idle=idle,
            retrycount=retrycount,
            force=force,
            justid=justid,
        )
        group = self.groups.get((stream_name, group_name))
        if group is None:
            raise FakeRedisError("NOGROUP No such key or consumer group")
        stream_map = dict(self.streams.get(stream_name, []))
        now = self.clock.now()
        claimed: list[Any] = []
        for entry_id in entry_ids:
            pending = group.pending.get(entry_id)
            if pending is None:
                if not force or entry_id not in stream_map:
                    continue
                group.pending[entry_id] = _FakePending(
                    consumer=consumer,
                    delivered_at=now,
                    delivery_count=retrycount if retrycount is not None else 1,
                )
            else:
                idle_ms = max(
                    0,
                    int((now - pending.delivered_at).total_seconds() * 1000),
                )
                if idle_ms < min_idle_time and not force:
                    continue
                pending.consumer = consumer
                pending.delivered_at = now
                if retrycount is not None:
                    pending.delivery_count = retrycount
                else:
                    pending.delivery_count += 1
            if justid:
                claimed.append(self._out(entry_id))
            else:
                fields = stream_map.get(entry_id, {})
                claimed.append(
                    (
                        self._out(entry_id),
                        {
                            self._out(key): self._out(value)
                            for key, value in fields.items()
                        },
                    )
                )
        return claimed

    def xrange(
        self,
        name: Any,
        min: Any = "-",
        max: Any = "+",
        count: int | None = None,
    ) -> Any:
        stream_name = _text(name)
        min_id = _text(min)
        max_id = _text(max)
        self._record("XRANGE", stream_name, min_id, max_id, count=count)
        entries: list[Any] = []
        for entry_id, fields in self.streams.get(stream_name, []):
            if min_id != "-" and _id_key(entry_id) < _id_key(min_id):
                continue
            if max_id != "+" and _id_key(entry_id) > _id_key(max_id):
                continue
            entries.append(
                (
                    self._out(entry_id),
                    {
                        self._out(key): self._out(value)
                        for key, value in fields.items()
                    },
                )
            )
            if count is not None and len(entries) >= count:
                break
        return entries

    def xdel(self, name: Any, *ids: Any) -> Any:
        stream_name = _text(name)
        entry_ids = {_text(entry_id) for entry_id in ids}
        self._record("XDEL", stream_name, *sorted(entry_ids))
        stream = self.streams.get(stream_name, [])
        before = len(stream)
        self.streams[stream_name] = [
            (entry_id, fields)
            for entry_id, fields in stream
            if entry_id not in entry_ids
        ]
        return before - len(self.streams[stream_name])

    def zadd(self, name: Any, mapping: dict[Any, float]) -> Any:
        zset_name = _text(name)
        decoded = {
            _text(member): float(score)
            for member, score in mapping.items()
        }
        self._record("ZADD", zset_name, decoded)
        zset = self.zsets.setdefault(zset_name, {})
        added = sum(1 for member in decoded if member not in zset)
        zset.update(decoded)
        return added

    def zrem(self, name: Any, *members: Any) -> Any:
        zset_name = _text(name)
        decoded = [_text(member) for member in members]
        self._record("ZREM", zset_name, *decoded)
        zset = self.zsets.get(zset_name, {})
        removed = 0
        for member in decoded:
            if zset.pop(member, None) is not None:
                removed += 1
        return removed

    def zrangebyscore(
        self,
        name: Any,
        min: Any,
        max: Any,
        start: int | None = None,
        num: int | None = None,
    ) -> Any:
        zset_name = _text(name)
        self._record(
            "ZRANGEBYSCORE",
            zset_name,
            min,
            max,
            start=start,
            num=num,
        )
        low = -math.inf if min == "-inf" else float(min)
        high = math.inf if max == "+inf" else float(max)
        zset = self.zsets.get(zset_name, {})
        items = sorted(
            (
                (member, score)
                for member, score in zset.items()
                if low <= score <= high
            ),
            key=lambda item: (item[1], item[0]),
        )
        offset = 0 if start is None else start
        if num is not None:
            items = items[offset : offset + num]
        else:
            items = items[offset:]
        return [self._out(member) for member, _ in items]

    def zrevrange(
        self,
        name: Any,
        start: int,
        end: int,
        withscores: bool = False,
    ) -> Any:
        zset_name = _text(name)
        self._record("ZREVRANGE", zset_name, start, end)
        zset = self.zsets.get(zset_name, {})
        items = sorted(
            zset.items(),
            key=lambda item: (item[1], item[0]),
            reverse=True,
        )
        stop = None if end == -1 else end + 1
        selected = items[start:stop]
        if withscores:
            return [(self._out(member), score) for member, score in selected]
        return [self._out(member) for member, _ in selected]

    def _purge_expired(self) -> None:
        now = self.clock.now()
        expired = [
            key for key, expiry in self.expiries.items() if expiry <= now
        ]
        for key in expired:
            self.strings.pop(key, None)
            self.expiries.pop(key, None)

    def set(
        self,
        name: Any,
        value: Any,
        ex: int | None = None,
        px: int | None = None,
        nx: bool = False,
        xx: bool = False,
    ) -> Any:
        key = _text(name)
        stored = _text(value)
        self._record("SET", key, stored, ex=ex, px=px, nx=nx, xx=xx)
        self._purge_expired()
        exists = key in self.strings
        if nx and exists:
            return None
        if xx and not exists:
            return None
        self.strings[key] = stored
        self.expiries.pop(key, None)
        if ex is not None:
            self.expiries[key] = self.clock.now() + timedelta(seconds=ex)
        elif px is not None:
            self.expiries[key] = self.clock.now() + timedelta(
                milliseconds=px
            )
        return True

    def get(self, name: Any) -> Any:
        key = _text(name)
        self._record("GET", key)
        self._purge_expired()
        value = self.strings.get(key)
        return None if value is None else self._out(value)

    def delete(self, *names: Any) -> Any:
        keys = [_text(name) for name in names]
        self._record("DELETE", *keys)
        self._purge_expired()
        removed = 0
        for key in keys:
            if key in self.strings:
                del self.strings[key]
                self.expiries.pop(key, None)
                removed += 1
            if key in self.zsets:
                del self.zsets[key]
                removed += 1
            if key in self.streams:
                del self.streams[key]
                removed += 1
        return removed


class SecretValue:
    def __repr__(self) -> str:
        return "SUPER_SECRET_TOKEN"


class QueueTaskModelTests(unittest.TestCase):
    def test_task_is_frozen_and_deep_copies_payload_and_headers(self) -> None:
        payload = {"workflow": {"id": "w1"}, "items": [1, 2]}
        headers = {"trace": "abc"}
        task = QueueTask(
            task_id="task-1",
            payload=payload,
            headers=headers,
            priority=3,
            max_attempts=4,
            idempotency_key="idem-1",
        )
        payload["workflow"]["id"] = "changed"
        payload["items"].append(3)
        headers["trace"] = "changed"

        self.assertEqual(
            task.payload,
            {"workflow": {"id": "w1"}, "items": [1, 2]},
        )
        self.assertEqual(task.headers, {"trace": "abc"})
        self.assertEqual(task.priority, 3)
        self.assertEqual(task.max_attempts, 4)
        with self.assertRaises(FrozenInstanceError):
            task.priority = 9  # type: ignore[misc]

        generated = QueueTask()
        self.assertTrue(generated.task_id)
        self.assertEqual(generated.payload, {})
        self.assertEqual(QueueTask(payload={"values": (1, 2)}).payload, {"values": [1, 2]})

    def test_task_validation_rejects_bad_inputs_without_leaking_values(self) -> None:
        cases = [
            lambda: QueueTask(task_id="   "),
            lambda: QueueTask(payload=["not", "a", "mapping"]),  # type: ignore[arg-type]
            lambda: QueueTask(payload={"secret": SecretValue()}),
            lambda: QueueTask(payload={"bad": float("nan")}),
            lambda: QueueTask(payload={"bad": datetime.now(timezone.utc)}),
            lambda: QueueTask(payload={1: "non-string-key"}),  # type: ignore[dict-item]
            lambda: QueueTask(priority=True),  # type: ignore[arg-type]
            lambda: QueueTask(priority=1.5),  # type: ignore[arg-type]
            lambda: QueueTask(max_attempts=0),
            lambda: QueueTask(max_attempts=True),  # type: ignore[arg-type]
            lambda: QueueTask(idempotency_key=" "),
            lambda: QueueTask(headers={"trace": 1}),  # type: ignore[dict-item]
            lambda: QueueTask(headers={1: "trace"}),  # type: ignore[dict-item]
        ]
        for factory in cases:
            with self.subTest(factory=factory):
                with self.assertRaises(QueueValidationError) as caught:
                    factory()
                error = caught.exception
                self.assertEqual(error.code, "QUEUE_VALIDATION_ERROR")
                self.assertIsInstance(error, QueueError)
                self.assertIsInstance(error, ValidationError)
                self.assertNotIn("SUPER_SECRET_TOKEN", str(error))
                self.assertNotIn("SUPER_SECRET_TOKEN", repr(error.details))

    def test_claim_and_dead_letter_models_validate_fields(self) -> None:
        task = make_task()
        with self.assertRaises(QueueValidationError):
            ClaimedTask(
                task=task,
                receipt="",
                attempt=1,
                claimed_at=NOW,
                visibility_deadline=NOW + timedelta(seconds=1),
            )
        with self.assertRaises(QueueValidationError):
            ClaimedTask(
                task=task,
                receipt="r",
                attempt=0,
                claimed_at=NOW,
                visibility_deadline=NOW + timedelta(seconds=1),
            )
        with self.assertRaises(QueueValidationError):
            ClaimedTask(
                task=task,
                receipt="r",
                attempt=1,
                claimed_at=NOW,
                visibility_deadline=NOW - timedelta(seconds=1),
            )
        with self.assertRaises(QueueValidationError):
            DeadLetter(
                letter_id="letter",
                task=task,
                attempts=0,
                failed_at=NOW,
            )
        with self.assertRaises(QueueValidationError):
            EnqueueResult(task=task, duplicate="yes")  # type: ignore[arg-type]


class InMemoryQueueOrderingTests(unittest.TestCase):
    def test_priority_order_and_fifo_within_priority(self) -> None:
        queue = InMemoryQueue(clock=FixedClock())
        for task_id, priority in [
            ("low-1", 1),
            ("high-1", 10),
            ("low-2", 1),
            ("mid-1", 5),
            ("high-2", 10),
        ]:
            queue.enqueue(make_task(task_id, priority=priority))

        claimed = queue.claim(limit=5)
        self.assertEqual(
            [item.task.task_id for item in claimed],
            ["high-1", "high-2", "mid-1", "low-1", "low-2"],
        )
        for item in claimed:
            self.assertEqual(item.attempt, 1)
            self.assertEqual(item.claimed_at, NOW)
            self.assertEqual(
                item.visibility_deadline,
                NOW + timedelta(seconds=60),
            )
            self.assertTrue(queue.ack(item))
        self.assertEqual(queue.claim(limit=2), [])
        self.assertIsNone(queue.dequeue())

    def test_delay_blocks_claims_until_clock_advances(self) -> None:
        clock = FixedClock()
        queue = InMemoryQueue(clock=clock)
        queue.enqueue(make_task("immediate"))
        queue.enqueue(make_task("delay-5", payload={"delay": 5}), delay=5.0)
        queue.enqueue(
            make_task("delay-10", payload={"delay": 10}),
            delay=timedelta(seconds=10),
        )

        first = queue.claim(limit=10)
        self.assertEqual([item.task.task_id for item in first], ["immediate"])
        self.assertEqual(queue.claim(limit=10), [])

        clock.advance(5)
        second = queue.dequeue()
        self.assertIsNotNone(second)
        assert second is not None
        self.assertEqual(second.task.task_id, "delay-5")
        self.assertEqual(queue.claim(limit=10), [])

        clock.advance(5)
        third = queue.dequeue()
        self.assertIsNotNone(third)
        assert third is not None
        self.assertEqual(third.task.task_id, "delay-10")

    def test_enqueue_rejects_invalid_task_and_delay(self) -> None:
        queue = InMemoryQueue()
        for bad_task in ("not-a-task", None, {"task_id": "x"}):
            with self.assertRaises(QueueValidationError):
                queue.enqueue(bad_task)  # type: ignore[arg-type]
        for bad_delay in (-1, float("nan"), float("inf"), True, "5", 10**12):
            with self.assertRaises(QueueValidationError):
                queue.enqueue(make_task(), delay=bad_delay)  # type: ignore[arg-type]

    def test_oversized_timeout_and_nack_delay_preserve_queue_state(self) -> None:
        queue = InMemoryQueue(
            clock=FixedClock(),
            visibility_timeout=10**12,
        )
        queue.enqueue(make_task("leased"))

        with self.assertRaises(QueueValidationError):
            queue.dequeue()
        claimed = queue.dequeue(visibility_timeout=30)
        assert claimed is not None
        self.assertEqual(claimed.task.task_id, "leased")
        self.assertEqual(claimed.attempt, 1)

        with self.assertRaises(QueueValidationError):
            queue.nack(claimed, delay=10**12)
        self.assertTrue(queue.ack(claimed))

    def test_queue_constructor_validates_settings(self) -> None:
        invalid_options = [
            {"name": " "},
            {"max_attempts": 0},
            {"max_attempts": True},
            {"visibility_timeout": 0},
            {"visibility_timeout": -1},
            {"idempotency_window": -1},
            {"base_backoff": -1},
            {"max_backoff": float("inf")},
            {"clock": object()},
        ]
        for options in invalid_options:
            with self.subTest(options=options):
                with self.assertRaises(QueueValidationError):
                    InMemoryQueue(**options)  # type: ignore[arg-type]

    def test_task_max_attempts_defaults_from_queue_and_can_override(self) -> None:
        queue = InMemoryQueue(max_attempts=5)
        defaulted = queue.enqueue(make_task("defaulted"))
        overridden = queue.enqueue(make_task("overridden", max_attempts=2))
        self.assertEqual(defaulted.task.max_attempts, 5)
        self.assertEqual(overridden.task.max_attempts, 2)
        claimed = {item.task.task_id: item for item in queue.claim(limit=2)}
        self.assertEqual(claimed["defaulted"].task.max_attempts, 5)
        self.assertEqual(claimed["overridden"].task.max_attempts, 2)


class InMemoryQueueIdempotencyTests(unittest.TestCase):
    def test_duplicate_returns_existing_task_and_does_not_requeue(self) -> None:
        clock = FixedClock()
        queue = InMemoryQueue(
            idempotency_window=timedelta(seconds=30),
            clock=clock,
        )
        first = queue.enqueue(
            make_task("first", payload={"v": 1}, idempotency_key="shared")
        )
        duplicate = queue.enqueue(
            make_task("second", payload={"v": 2}, idempotency_key="shared")
        )
        self.assertFalse(first.duplicate)
        self.assertTrue(duplicate.duplicate)
        self.assertEqual(duplicate.task.task_id, "first")
        self.assertEqual(duplicate.task.payload, {"v": 1})

        claimed = queue.claim(limit=10)
        self.assertEqual([item.task.task_id for item in claimed], ["first"])
        self.assertTrue(queue.ack(claimed[0]))
        still_duplicate = queue.enqueue(
            make_task("third", idempotency_key="shared")
        )
        self.assertTrue(still_duplicate.duplicate)
        self.assertEqual(still_duplicate.task.task_id, "first")
        self.assertEqual(queue.claim(limit=10), [])

    def test_idempotency_key_reusable_after_window_or_when_window_zero(self) -> None:
        clock = FixedClock()
        queue = InMemoryQueue(idempotency_window=30, clock=clock)
        queue.enqueue(make_task("first", idempotency_key="key"))
        clock.advance(29.9)
        self.assertTrue(
            queue.enqueue(make_task("dup", idempotency_key="key")).duplicate
        )
        clock.advance(0.1)
        later = queue.enqueue(make_task("later", idempotency_key="key"))
        self.assertFalse(later.duplicate)
        self.assertEqual(later.task.task_id, "later")

        no_dedupe = InMemoryQueue(idempotency_window=0, clock=clock)
        a = no_dedupe.enqueue(make_task("a", idempotency_key="key"))
        b = no_dedupe.enqueue(make_task("b", idempotency_key="key"))
        self.assertFalse(a.duplicate)
        self.assertFalse(b.duplicate)
        self.assertEqual(
            [item.task.task_id for item in no_dedupe.claim(limit=2)],
            ["a", "b"],
        )

    def test_tasks_without_idempotency_key_are_never_deduplicated(self) -> None:
        queue = InMemoryQueue()
        first = queue.enqueue(make_task("a"))
        second = queue.enqueue(make_task("b"))
        self.assertFalse(first.duplicate)
        self.assertFalse(second.duplicate)
        self.assertEqual(
            [item.task.task_id for item in queue.claim(limit=2)],
            ["a", "b"],
        )

    def test_concurrent_duplicate_enqueues_only_queue_once(self) -> None:
        queue = InMemoryQueue()

        def enqueue_one(index: int) -> bool:
            result = queue.enqueue(
                make_task(f"task-{index}", idempotency_key="shared-key")
            )
            return result.duplicate

        with ThreadPoolExecutor(max_workers=8) as executor:
            duplicates = list(executor.map(enqueue_one, range(32)))
        self.assertEqual(sum(duplicates), 31)
        self.assertEqual(len(queue.claim(limit=10)), 1)


class InMemoryQueueLeaseTests(unittest.TestCase):
    def test_visibility_timeout_reclaims_task_and_fences_old_receipt(self) -> None:
        clock = FixedClock()
        queue = InMemoryQueue(
            max_attempts=3,
            visibility_timeout=30,
            clock=clock,
        )
        queue.enqueue(make_task("t1"))
        first = queue.dequeue(consumer="worker-1")
        self.assertIsNotNone(first)
        assert first is not None
        self.assertEqual(first.attempt, 1)
        self.assertEqual(first.consumer, "worker-1")
        self.assertEqual(
            first.visibility_deadline,
            NOW + timedelta(seconds=30),
        )
        self.assertIsNone(queue.dequeue(consumer="worker-2"))

        clock.advance(29)
        self.assertIsNone(queue.dequeue(consumer="worker-2"))
        clock.advance(1)
        second = queue.dequeue(consumer="worker-2")
        self.assertIsNotNone(second)
        assert second is not None
        self.assertEqual(second.attempt, 2)
        self.assertEqual(second.consumer, "worker-2")
        self.assertNotEqual(second.receipt, first.receipt)

        self.assertFalse(queue.ack(first))
        self.assertFalse(queue.nack(first, error="late"))
        self.assertTrue(queue.ack(second.receipt))
        self.assertFalse(queue.ack(second.receipt))
        self.assertIsNone(queue.dequeue())

    def test_ack_accepts_claimed_task_and_rejects_invalid_receipts(self) -> None:
        queue = InMemoryQueue()
        queue.enqueue(make_task("t1"))
        claimed = queue.dequeue()
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertTrue(queue.ack(claimed))
        self.assertFalse(queue.ack("unknown-receipt"))
        with self.assertRaises(QueueValidationError):
            queue.ack("")
        with self.assertRaises(QueueValidationError):
            queue.ack(123)  # type: ignore[arg-type]

    def test_visibility_timeout_exhaustion_moves_task_to_dead_letters(self) -> None:
        clock = FixedClock()
        queue = InMemoryQueue(
            max_attempts=2,
            visibility_timeout=10,
            clock=clock,
        )
        queue.enqueue(make_task("t1", payload={"step": 1}))
        first = queue.dequeue()
        self.assertIsNotNone(first)
        clock.advance(10)
        second = queue.dequeue()
        self.assertIsNotNone(second)
        assert second is not None
        self.assertEqual(second.attempt, 2)
        clock.advance(10)

        self.assertEqual(queue.claim(limit=5), [])
        letters = queue.dead_letters()
        self.assertEqual(len(letters), 1)
        letter = letters[0]
        self.assertEqual(letter.task.task_id, "t1")
        self.assertEqual(letter.task.payload, {"step": 1})
        self.assertEqual(letter.attempts, 2)
        self.assertEqual(letter.last_error, VISIBILITY_TIMEOUT_ERROR)
        self.assertEqual(letter.failed_at, NOW + timedelta(seconds=20))
        self.assertEqual(queue.claim(limit=5), [])


class InMemoryQueueRetryAndDeadLetterTests(unittest.TestCase):
    def test_nack_backoff_sequence_and_explicit_delay_override(self) -> None:
        clock = FixedClock()
        queue = InMemoryQueue(
            max_attempts=5,
            visibility_timeout=30,
            base_backoff=1.0,
            max_backoff=3.0,
            clock=clock,
        )
        queue.enqueue(make_task("t1"))

        attempt = queue.dequeue()
        assert attempt is not None
        self.assertEqual(attempt.attempt, 1)
        self.assertTrue(queue.nack(attempt, error="attempt-1 failed"))
        self.assertIsNone(queue.dequeue())
        clock.advance(0.99)
        self.assertIsNone(queue.dequeue())
        clock.advance(0.01)

        attempt = queue.dequeue()
        assert attempt is not None
        self.assertEqual(attempt.attempt, 2)
        self.assertTrue(queue.nack(attempt, error="attempt-2 failed"))
        clock.advance(1.99)
        self.assertIsNone(queue.dequeue())
        clock.advance(0.01)

        attempt = queue.dequeue()
        assert attempt is not None
        self.assertEqual(attempt.attempt, 3)
        self.assertTrue(queue.nack(attempt, error="attempt-3 failed"))
        clock.advance(2.99)
        self.assertIsNone(queue.dequeue())
        clock.advance(0.01)

        attempt = queue.dequeue()
        assert attempt is not None
        self.assertEqual(attempt.attempt, 4)
        self.assertTrue(
            queue.nack(attempt, error="immediate", delay=timedelta(0))
        )
        attempt = queue.dequeue()
        assert attempt is not None
        self.assertEqual(attempt.attempt, 5)
        self.assertTrue(queue.ack(attempt))

    def test_nack_at_max_attempts_dead_letters_and_truncates_error(self) -> None:
        clock = FixedClock()
        queue = InMemoryQueue(
            max_attempts=2,
            base_backoff=0,
            clock=clock,
        )
        queue.enqueue(make_task("t1", payload={"value": 7}))
        first = queue.dequeue()
        assert first is not None
        self.assertTrue(queue.nack(first, error="e" * 1000))
        second = queue.dequeue()
        assert second is not None
        self.assertEqual(second.attempt, 2)
        self.assertTrue(queue.nack(second, error="final failure"))

        self.assertIsNone(queue.dequeue())
        letters = queue.dead_letters()
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0].attempts, 2)
        self.assertEqual(letters[0].last_error, "final failure")
        self.assertEqual(letters[0].task.payload, {"value": 7})

        # Long error from the first attempt was truncated in storage.
        other = InMemoryQueue(max_attempts=1, base_backoff=0)
        other.enqueue(make_task("t2"))
        claimed = other.dequeue()
        assert claimed is not None
        self.assertTrue(other.nack(claimed, error="x" * 2000))
        self.assertEqual(
            len(other.dead_letters()[0].last_error or ""),
            MAX_ERROR_LENGTH,
        )

    def test_nack_false_for_unknown_and_validation_for_bad_arguments(self) -> None:
        queue = InMemoryQueue()
        self.assertFalse(queue.nack("missing"))
        queue.enqueue(make_task("t1"))
        claimed = queue.dequeue()
        assert claimed is not None
        with self.assertRaises(QueueValidationError):
            queue.nack(claimed, error=123)  # type: ignore[arg-type]
        with self.assertRaises(QueueValidationError):
            queue.nack(claimed, delay=-1)
        self.assertTrue(queue.nack(claimed))

    def test_dead_letter_query_pagination_and_snapshot_isolation(self) -> None:
        clock = FixedClock()
        queue = InMemoryQueue(max_attempts=1, base_backoff=0, clock=clock)
        for index in range(3):
            task_id = f"dead-{index}"
            queue.enqueue(
                make_task(task_id, payload={"index": index, "items": [index]})
            )
            claimed = queue.dequeue()
            assert claimed is not None
            self.assertTrue(queue.nack(claimed, error=f"error-{index}"))
            clock.advance(1)

        page = queue.dead_letters(limit=2, offset=0)
        self.assertEqual([letter.task.task_id for letter in page], ["dead-0", "dead-1"])
        second_page = queue.dead_letters(limit=2, offset=1)
        self.assertEqual(
            [letter.task.task_id for letter in second_page],
            ["dead-1", "dead-2"],
        )
        self.assertEqual(queue.dead_letters(limit=5, offset=3), [])
        self.assertEqual(page[0].last_error, "error-0")
        self.assertEqual(page[0].failed_at, NOW)

        page[0].task.payload["items"].append(99)  # type: ignore[union-attr]
        refreshed = queue.dead_letters(limit=1, offset=0)
        self.assertEqual(refreshed[0].task.payload["items"], [0])

        for bad_limit, bad_offset in [(0, 0), (True, 0), (1, -1), (1, True)]:
            with self.assertRaises(QueueValidationError):
                queue.dead_letters(limit=bad_limit, offset=bad_offset)  # type: ignore[arg-type]

    def test_redeliver_resets_attempts_and_allows_priority_delay_override(self) -> None:
        clock = FixedClock()
        queue = InMemoryQueue(max_attempts=1, base_backoff=0, clock=clock)
        queue.enqueue(make_task("t1", payload={"v": 1}, priority=2))
        claimed = queue.dequeue()
        assert claimed is not None
        self.assertTrue(queue.nack(claimed, error="boom"))
        letter = queue.dead_letters()[0]

        redelivered = queue.redeliver(letter.letter_id, priority=9, delay=5)
        self.assertEqual(redelivered.task_id, "t1")
        self.assertEqual(redelivered.priority, 9)
        self.assertEqual(redelivered.max_attempts, 1)
        self.assertEqual(redelivered.payload, {"v": 1})
        self.assertEqual(queue.dead_letters(), [])
        self.assertIsNone(queue.dequeue())

        clock.advance(5)
        again = queue.dequeue()
        assert again is not None
        self.assertEqual(again.task.priority, 9)
        self.assertEqual(again.attempt, 1)
        self.assertTrue(queue.nack(again, error="failed again"))
        self.assertEqual(len(queue.dead_letters()), 1)

        with self.assertRaises(DeadLetterNotFoundError):
            queue.redeliver("missing-letter")
        with self.assertRaises(QueueValidationError):
            queue.redeliver("")
        with self.assertRaises(QueueValidationError):
            queue.redeliver("anything", priority=True)  # type: ignore[arg-type]

    def test_concurrent_claims_never_deliver_the_same_task(self) -> None:
        queue = InMemoryQueue(max_attempts=1, visibility_timeout=60)
        total = 60
        for index in range(total):
            queue.enqueue(make_task(f"task-{index}"))
        results: list[str] = []
        results_lock = Lock()

        def worker() -> None:
            while True:
                claimed = queue.dequeue()
                if claimed is None:
                    return
                with results_lock:
                    results.append(claimed.task.task_id)
                queue.ack(claimed)

        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(lambda _: worker(), range(8)))
        self.assertEqual(len(results), total)
        self.assertEqual(len(set(results)), total)

    def test_clock_must_be_aware_and_is_normalized_to_utc(self) -> None:
        naive = InMemoryQueue(clock=lambda: datetime(2026, 1, 1, 12, 0))
        with self.assertRaises(QueueValidationError):
            naive.enqueue(make_task())
        with self.assertRaises(QueueValidationError):
            bad_queue = InMemoryQueue(
                clock=lambda: "not-a-datetime"  # type: ignore[arg-type,return-value]
            )
            bad_queue.enqueue(make_task())

        shanghai_tz = timezone(timedelta(hours=8))
        clock = FixedClock(datetime(2026, 1, 1, 20, 0, tzinfo=shanghai_tz))
        queue = InMemoryQueue(clock=clock, visibility_timeout=15)
        queue.enqueue(make_task())
        claimed = queue.dequeue()
        assert claimed is not None
        self.assertEqual(claimed.claimed_at, datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(
            claimed.visibility_deadline,
            datetime(2026, 1, 1, 12, 0, 15, tzinfo=timezone.utc),
        )

    def test_claim_argument_validation(self) -> None:
        queue = InMemoryQueue()
        for kwargs in [
            {"limit": 0},
            {"limit": -1},
            {"limit": True},
            {"visibility_timeout": 0},
            {"visibility_timeout": -5},
            {"visibility_timeout": "10"},
            {"consumer": "   "},
        ]:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(QueueValidationError):
                    queue.claim(**kwargs)  # type: ignore[arg-type]

    def test_protocol_conformance(self) -> None:
        self.assertIsInstance(InMemoryQueue(), TaskQueue)


class RedisStreamsQueueCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FixedClock()
        self.fake = FakeRedis(self.clock)
        self.queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w1",
            clock=self.clock,
            max_attempts=4,
            visibility_timeout=30,
            idempotency_window=30,
            base_backoff=1.0,
            max_backoff=10.0,
        )

    def test_enqueue_maps_xadd_priority_index_group_and_idempotency(self) -> None:
        result = self.queue.enqueue(
            make_task(
                "t1",
                payload={"value": 1, "items": [1, 2]},
                priority=5,
                idempotency_key="idem-1",
                headers={"trace": "abc"},
            )
        )
        self.assertFalse(result.duplicate)
        self.assertEqual(result.task.max_attempts, 4)

        xadds = self.fake.commands_named("XADD")
        self.assertEqual(len(xadds), 1)
        args, kwargs = xadds[0]
        self.assertEqual(args[0], "ff:q:p:5")
        fields = args[1]
        self.assertEqual(fields["task_id"], "t1")
        self.assertEqual(fields["priority"], "5")
        self.assertEqual(fields["max_attempts"], "4")
        self.assertEqual(fields["attempts"], "0")
        self.assertEqual(fields["idempotency_key"], "idem-1")
        self.assertEqual(json.loads(fields["payload"]), {"value": 1, "items": [1, 2]})
        self.assertEqual(json.loads(fields["headers"]), {"trace": "abc"})
        self.assertEqual(kwargs["id"], "*")

        zadds = self.fake.commands_named("ZADD")
        self.assertEqual(
            zadds[0][0][0],
            "ff:q:priorities",
        )
        self.assertEqual(zadds[0][0][1], {"5": 5.0})

        group_creates = self.fake.commands_named("XGROUP CREATE")
        self.assertEqual(group_creates[0][0], ("ff:q:p:5", "workers"))
        self.assertEqual(group_creates[0][1]["id"], "0")
        self.assertTrue(group_creates[0][1]["mkstream"])

        sets = self.fake.commands_named("SET")
        self.assertEqual(len(sets), 1)
        key, envelope = sets[0][0]
        self.assertTrue(key.startswith("ff:q:seen:"))
        self.assertEqual(sets[0][1]["px"], 30000)
        self.assertTrue(sets[0][1]["nx"])
        envelope_fields = json.loads(envelope)
        self.assertEqual(envelope_fields["task_id"], "t1")

        duplicate = self.queue.enqueue(
            make_task(
                "t2",
                payload={"value": 2},
                priority=7,
                idempotency_key="idem-1",
            )
        )
        self.assertTrue(duplicate.duplicate)
        self.assertEqual(duplicate.task.task_id, "t1")
        self.assertEqual(duplicate.task.payload, {"value": 1, "items": [1, 2]})
        self.assertEqual(len(self.fake.commands_named("XADD")), 1)
        self.assertEqual(len(self.fake.commands_named("ZADD")), 1)
        self.assertIn("GET", self.fake.command_names())

    def test_delay_uses_zset_and_promotes_when_due(self) -> None:
        result = self.queue.enqueue(
            make_task("delayed", priority=7),
            delay=10,
        )
        self.assertFalse(result.duplicate)
        self.assertEqual(self.fake.commands_named("XADD"), [])
        self.assertEqual(self.fake.commands_named("XGROUP CREATE"), [])

        zadds = self.fake.commands_named("ZADD")
        self.assertEqual(len(zadds), 1)
        self.assertEqual(zadds[0][0][0], "ff:q:delayed")
        mapping = zadds[0][0][1]
        self.assertEqual(len(mapping), 1)
        member, score = next(iter(mapping.items()))
        self.assertIn("|", member)
        self.assertEqual(score, (NOW + timedelta(seconds=10)).timestamp() * 1000)

        self.assertEqual(self.queue.claim(limit=1), [])
        self.assertEqual(self.fake.commands_named("XADD"), [])

        self.clock.advance(10)
        claimed = self.queue.claim(limit=1)
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0].task.task_id, "delayed")
        self.assertEqual(claimed[0].task.priority, 7)
        self.assertEqual(claimed[0].attempt, 1)
        self.assertEqual(claimed[0].claimed_at, NOW + timedelta(seconds=10))
        names = self.fake.command_names()
        self.assertIn("ZRANGEBYSCORE", names)
        self.assertIn("ZREM", names)
        self.assertIn("XADD", names)
        self.assertIn("XREADGROUP", names)
        self.assertEqual(self.fake.zsets["ff:q:delayed"], {})
        xadd_args = self.fake.commands_named("XADD")[-1][0]
        self.assertEqual(xadd_args[0], "ff:q:p:7")

    def test_claim_priority_xreadgroup_and_ack_xack(self) -> None:
        self.queue.enqueue(make_task("low", priority=0))
        self.queue.enqueue(make_task("high-1", priority=10))
        self.queue.enqueue(make_task("high-2", priority=10))

        first = self.queue.dequeue()
        self.assertIsNotNone(first)
        assert first is not None
        self.assertEqual(first.task.task_id, "high-1")
        self.assertEqual(first.attempt, 1)
        self.assertEqual(first.consumer, "w1")
        self.assertEqual(
            first.visibility_deadline,
            NOW + timedelta(seconds=30),
        )
        self.assertTrue(first.receipt.startswith("10|"))
        self.assertTrue(first.receipt.endswith("|1"))

        reads = self.fake.commands_named("XREADGROUP")
        self.assertTrue(any(args[2] == {"ff:q:p:10": ">"} for args, _ in reads))
        self.assertFalse(any(args[2] == {"ff:q:p:0": ">"} for args, _ in reads))

        self.assertTrue(self.queue.ack(first))
        xacks = self.fake.commands_named("XACK")
        self.assertEqual(len(xacks), 1)
        self.assertEqual(xacks[0][0][0], "ff:q:p:10")
        self.assertEqual(xacks[0][0][1], "workers")
        entry_id = first.receipt.split("|")[1]
        self.assertEqual(xacks[0][0][2], entry_id)

        self.assertFalse(self.queue.ack(first))
        self.assertEqual(len(self.fake.commands_named("XACK")), 1)

        second = self.queue.dequeue(consumer="w2")
        third = self.queue.dequeue()
        assert second is not None and third is not None
        self.assertEqual(second.task.task_id, "high-2")
        self.assertEqual(second.consumer, "w2")
        self.assertEqual(third.task.task_id, "low")
        self.assertIsNone(self.queue.dequeue())
        self.assertFalse(self.queue.ack("malformed"))
        self.assertFalse(self.queue.ack("0|999-0|1"))

    def test_visibility_timeout_reclaims_via_xpending_xclaim_and_fences_receipts(self) -> None:
        queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w1",
            clock=self.clock,
            visibility_timeout=20,
            max_attempts=3,
        )
        queue.enqueue(make_task("t1"))
        first = queue.dequeue()
        assert first is not None
        self.assertEqual(first.attempt, 1)
        self.assertTrue(first.receipt.endswith("|1"))
        self.assertIsNone(queue.dequeue())

        self.clock.advance(20)
        second = queue.dequeue(consumer="w2")
        self.assertIsNotNone(second)
        assert second is not None
        self.assertEqual(second.attempt, 2)
        self.assertEqual(second.consumer, "w2")
        self.assertEqual(second.receipt.split("|")[1], first.receipt.split("|")[1])
        self.assertTrue(second.receipt.endswith("|2"))

        pending_commands = self.fake.commands_named("XPENDING")
        self.assertTrue(
            any(kwargs.get("idle") == 20000 for _, kwargs in pending_commands)
        )
        claims = self.fake.commands_named("XCLAIM")
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0][0][4], [first.receipt.split("|")[1]])
        self.assertEqual(claims[0][1]["retrycount"], 2)
        group = self.fake.groups[("ff:q:p:0", "workers")]
        self.assertEqual(group.pending[next(iter(group.pending))].delivery_count, 2)

        self.assertFalse(queue.ack(first))
        self.assertFalse(queue.nack(first, error="late"))
        self.assertTrue(queue.ack(second))
        self.assertFalse(queue.ack(second))
        self.assertEqual(self.fake.groups[("ff:q:p:0", "workers")].pending, {})

    def test_visibility_timeout_exhaustion_dead_letters_in_redis(self) -> None:
        queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w1",
            clock=self.clock,
            visibility_timeout=10,
            max_attempts=1,
        )
        queue.enqueue(make_task("t1", payload={"v": 1}))
        first = queue.dequeue()
        assert first is not None
        self.assertEqual(first.attempt, 1)

        self.clock.advance(10)
        self.assertEqual(queue.claim(limit=1), [])
        letters = queue.dead_letters()
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0].task.task_id, "t1")
        self.assertEqual(letters[0].attempts, 1)
        self.assertEqual(letters[0].last_error, VISIBILITY_TIMEOUT_ERROR)
        self.assertIn("XCLAIM", self.fake.command_names())
        dead_adds = [
            args
            for args, _ in self.fake.commands_named("XADD")
            if args[0] == "ff:q:dead"
        ]
        self.assertEqual(len(dead_adds), 1)
        self.assertEqual(dead_adds[0][1]["attempts"], "1")
        self.assertEqual(
            dead_adds[0][1]["last_error"],
            VISIBILITY_TIMEOUT_ERROR,
        )

    def test_nack_requeues_with_backoff_and_xack(self) -> None:
        queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w1",
            clock=self.clock,
            visibility_timeout=30,
            max_attempts=4,
            base_backoff=1.0,
            max_backoff=10.0,
        )
        queue.enqueue(make_task("t1"))
        first = queue.dequeue()
        assert first is not None
        self.assertEqual(first.attempt, 1)

        self.assertTrue(queue.nack(first, error="boom"))
        self.assertEqual(len(self.fake.commands_named("XACK")), 1)
        self.assertEqual(
            len(self.fake.groups[("ff:q:p:0", "workers")].pending),
            0,
        )
        delayed = self.fake.zsets["ff:q:delayed"]
        self.assertEqual(len(delayed), 1)
        self.assertIsNone(queue.dequeue())

        self.clock.advance(1)
        second = queue.dequeue()
        self.assertIsNotNone(second)
        assert second is not None
        self.assertEqual(second.attempt, 2)
        self.assertTrue(queue.nack(second, error="boom2", delay=0))
        third = self.queue.dequeue()
        self.assertIsNotNone(third)
        assert third is not None
        self.assertEqual(third.attempt, 3)
        self.assertTrue(queue.ack(third))

        xadds = self.fake.commands_named("XADD")
        ready_requeues = [
            fields for args, _ in xadds if args[0] == "ff:q:p:0" for fields in [args[1]]
        ]
        self.assertEqual(
            [fields["attempts"] for fields in ready_requeues],
            ["0", "1", "2"],
        )

    def test_nack_at_max_attempts_moves_to_dead_letter_stream(self) -> None:
        queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w1",
            clock=self.clock,
            max_attempts=2,
            base_backoff=0,
        )
        queue.enqueue(make_task("t1", payload={"v": 7}))
        first = queue.dequeue()
        assert first is not None
        self.assertTrue(queue.nack(first, error="first"))
        second = queue.dequeue()
        assert second is not None
        self.assertEqual(second.attempt, 2)
        self.assertTrue(queue.nack(second, error="final"))

        self.assertIsNone(queue.dequeue())
        letters = queue.dead_letters()
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0].attempts, 2)
        self.assertEqual(letters[0].last_error, "final")
        self.assertEqual(letters[0].task.payload, {"v": 7})
        dead_adds = [
            args[1]
            for args, _ in self.fake.commands_named("XADD")
            if args[0] == "ff:q:dead"
        ]
        self.assertEqual(len(dead_adds), 1)
        self.assertEqual(dead_adds[0]["attempts"], "2")
        self.assertFalse(queue.nack(second))
        self.assertFalse(queue.nack("0|999-0|1"))

    def test_nack_validation_and_error_truncation(self) -> None:
        queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w1",
            clock=self.clock,
            max_attempts=1,
            base_backoff=0,
        )
        queue.enqueue(make_task("t1"))
        claimed = queue.dequeue()
        assert claimed is not None
        with self.assertRaises(QueueValidationError):
            queue.nack(claimed, error=1)  # type: ignore[arg-type]
        with self.assertRaises(QueueValidationError):
            queue.nack(claimed, delay=-1)
        self.assertTrue(queue.nack(claimed, error="z" * 2000))
        self.assertEqual(
            len(queue.dead_letters()[0].last_error or ""),
            MAX_ERROR_LENGTH,
        )

    def test_dead_letter_pagination_and_redeliver(self) -> None:
        queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w1",
            clock=self.clock,
            max_attempts=1,
            base_backoff=0,
        )
        for index in range(3):
            queue.enqueue(make_task(f"d{index}", payload={"index": index}))
            claimed = queue.dequeue()
            assert claimed is not None
            self.assertTrue(queue.nack(claimed, error=f"error-{index}", delay=0))
            self.clock.advance(1)

        page = queue.dead_letters(limit=2, offset=0)
        self.assertEqual([letter.task.task_id for letter in page], ["d0", "d1"])
        second_page = queue.dead_letters(limit=2, offset=1)
        self.assertEqual(
            [letter.task.task_id for letter in second_page],
            ["d1", "d2"],
        )
        self.assertEqual(queue.dead_letters(limit=10, offset=5), [])
        letter = page[0]
        self.assertIn("XRANGE", self.fake.command_names())

        redelivered = queue.redeliver(letter.letter_id, priority=9, delay=5)
        self.assertEqual(redelivered.task_id, "d0")
        self.assertEqual(redelivered.priority, 9)
        self.assertEqual(redelivered.max_attempts, 1)
        self.assertEqual(redelivered.payload, {"index": 0})
        self.assertEqual(len(queue.dead_letters(limit=10)), 2)
        self.assertIn("XDEL", self.fake.command_names())
        self.assertEqual(len(self.fake.zsets["ff:q:delayed"]), 1)
        self.assertEqual(queue.dead_letters(limit=10)[0].task.task_id, "d1")

        self.assertIsNone(queue.dequeue())
        self.clock.advance(5)
        again = queue.dequeue()
        self.assertIsNotNone(again)
        assert again is not None
        self.assertEqual(again.task.task_id, "d0")
        self.assertEqual(again.task.priority, 9)
        self.assertEqual(again.attempt, 1)
        self.assertTrue(queue.nack(again, error="second failure", delay=0))
        self.assertEqual(len(queue.dead_letters(limit=10)), 3)

        with self.assertRaises(DeadLetterNotFoundError):
            queue.redeliver("999999-0")
        with self.assertRaises(DeadLetterNotFoundError):
            queue.redeliver("not-a-stream-id")
        with self.assertRaises(QueueValidationError):
            queue.redeliver("")
        with self.assertRaises(QueueValidationError):
            queue.redeliver(letter.letter_id, priority=True)  # type: ignore[arg-type]

    def test_claim_reclaims_stale_pending_before_new_messages(self) -> None:
        queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w1",
            clock=self.clock,
            visibility_timeout=10,
            max_attempts=5,
        )
        queue.enqueue(make_task("first"))
        queue.enqueue(make_task("second"))
        claimed = queue.dequeue()
        assert claimed is not None
        self.assertEqual(claimed.task.task_id, "first")
        self.clock.advance(10)
        queue.enqueue(make_task("third", priority=10))

        reclaimer = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w2",
            clock=self.clock,
            visibility_timeout=10,
            max_attempts=5,
        )
        reclaimed = reclaimer.claim(limit=1)
        self.assertEqual(len(reclaimed), 1)
        self.assertEqual(reclaimed[0].task.task_id, "first")
        self.assertEqual(reclaimed[0].attempt, 2)
        self.assertEqual(reclaimed[0].consumer, "w2")

        next_claim = reclaimer.dequeue()
        assert next_claim is not None
        self.assertEqual(next_claim.task.task_id, "third")
        self.assertEqual(next_claim.task.priority, 10)

    def test_claim_batch_limit_and_argument_validation(self) -> None:
        queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w1",
            clock=self.clock,
        )
        for task_id, priority in [("a", 1), ("b", 3), ("c", 2)]:
            queue.enqueue(make_task(task_id, priority=priority))
        claimed = queue.claim(limit=2)
        self.assertEqual([item.task.task_id for item in claimed], ["b", "c"])
        self.assertEqual([item.task.task_id for item in queue.claim(limit=5)], ["a"])
        self.assertEqual(queue.claim(limit=5), [])
        self.assertIsNone(queue.dequeue())

        for kwargs in [
            {"limit": 0},
            {"limit": True},
            {"visibility_timeout": 0},
            {"visibility_timeout": -1},
            {"consumer": "  "},
        ]:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(QueueValidationError):
                    queue.claim(**kwargs)  # type: ignore[arg-type]

    def test_task_level_max_attempts_and_window_zero(self) -> None:
        queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w1",
            clock=self.clock,
            max_attempts=5,
            idempotency_window=0,
        )
        first = queue.enqueue(make_task("a", max_attempts=1, idempotency_key="k"))
        second = queue.enqueue(make_task("b", idempotency_key="k"))
        self.assertFalse(first.duplicate)
        self.assertFalse(second.duplicate)
        self.assertEqual(first.task.max_attempts, 1)
        self.assertEqual(second.task.max_attempts, 5)
        self.assertEqual(self.fake.commands_named("SET"), [])

        claimed = queue.dequeue()
        assert claimed is not None
        self.assertEqual(claimed.task.task_id, "a")
        self.assertTrue(queue.nack(claimed, error="fail", delay=0))
        self.assertEqual(len(queue.dead_letters()), 1)

    def test_idempotency_expires_with_redis_ttl(self) -> None:
        queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w1",
            clock=self.clock,
            idempotency_window=2,
        )
        first = queue.enqueue(make_task("a", idempotency_key="k"))
        duplicate = queue.enqueue(make_task("b", idempotency_key="k"))
        self.assertFalse(first.duplicate)
        self.assertTrue(duplicate.duplicate)

        self.clock.advance(2)
        later = queue.enqueue(make_task("c", idempotency_key="k"))
        self.assertFalse(later.duplicate)
        self.assertEqual(later.task.task_id, "c")

    def test_max_stream_length_is_forwarded_to_xadd(self) -> None:
        queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            clock=self.clock,
            max_stream_length=25,
        )
        queue.enqueue(make_task("t1"))
        _, kwargs = self.fake.commands_named("XADD")[0]
        self.assertEqual(kwargs["maxlen"], 25)
        self.assertTrue(kwargs["approximate"])

    def test_corrupt_stream_and_delayed_entries_are_quarantined(self) -> None:
        queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w1",
            clock=self.clock,
        )
        queue.enqueue(make_task("good"))
        self.fake.xadd("ff:q:p:0", {"task_id": "bad", "payload": "{not-json"})
        first = queue.dequeue()
        assert first is not None
        self.assertEqual(first.task.task_id, "good")
        self.assertIsNone(queue.dequeue())
        letters = queue.dead_letters()
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0].last_error, "corrupt queued task")
        self.assertEqual(letters[0].attempts, 1)

        self.fake.zadd("ff:q:delayed", {"broken|{not-json": 0.0})
        self.assertIsNone(queue.dequeue())
        self.assertEqual(self.fake.zsets["ff:q:delayed"], {})
        letters = queue.dead_letters()
        self.assertEqual(len(letters), 2)
        self.assertEqual(letters[1].last_error, "corrupt delayed task")

    def test_corrupt_message_stays_pending_until_dead_letter_write_succeeds(self) -> None:
        self.queue.enqueue(make_task("good"))
        good = self.queue.dequeue()
        assert good is not None
        self.assertTrue(self.queue.ack(good))
        self.fake.xadd("ff:q:p:0", {"task_id": "bad", "payload": "{not-json"})
        self.fake.fail_next("XADD", FakeRedisError("dlq unavailable"))

        with self.assertRaises(QueueBackendError) as caught:
            self.queue.dequeue()
        self.assertEqual(caught.exception.operation, "xadd")
        group = self.fake.groups[("ff:q:p:0", "workers")]
        self.assertEqual(len(group.pending), 1)
        self.assertEqual(self.queue.dead_letters(), [])

        self.clock.advance(30)
        self.assertIsNone(self.queue.dequeue())
        self.assertEqual(group.pending, {})
        letters = self.queue.dead_letters()
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0].last_error, "corrupt queued task")

    def test_oversized_delay_and_timeout_do_not_consume_redis_messages(self) -> None:
        queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w1",
            clock=self.clock,
            visibility_timeout=10**12,
        )
        with self.assertRaises(QueueValidationError):
            queue.enqueue(make_task("delayed"), delay=10**12)
        self.assertEqual(self.fake.commands_named("XADD"), [])

        queue.enqueue(make_task("leased"))
        with self.assertRaises(QueueValidationError):
            queue.dequeue()
        group = self.fake.groups[("ff:q:p:0", "workers")]
        self.assertEqual(group.pending, {})

        claimed = queue.dequeue(visibility_timeout=30)
        assert claimed is not None
        self.assertEqual(claimed.task.task_id, "leased")
        with self.assertRaises(QueueValidationError):
            queue.nack(claimed, delay=10**12)
        self.assertTrue(queue.ack(claimed))

    def test_protocol_conformance_and_client_validation(self) -> None:
        self.assertIsInstance(self.queue, TaskQueue)
        self.assertIsInstance(self.fake, RedisStreamsClient)
        with self.assertRaises(QueueValidationError) as caught:
            RedisStreamsQueue(object())  # type: ignore[arg-type]
        self.assertTrue(caught.exception.details["missing"])
        with self.assertRaises(QueueValidationError):
            RedisStreamsQueue(self.fake, stream="")
        with self.assertRaises(QueueValidationError):
            RedisStreamsQueue(self.fake, max_attempts=0)
        with self.assertRaises(QueueValidationError):
            RedisStreamsQueue(self.fake, visibility_timeout=0)


class RedisStreamsQueueErrorAndFactoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FixedClock()
        self.fake = FakeRedis(self.clock)
        self.queue = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            clock=self.clock,
            idempotency_window=30,
        )

    def test_backend_error_redacts_raw_exception_and_cleans_seen_key(self) -> None:
        self.fake.fail_next(
            "XADD",
            RuntimeError(
                "redis://user:super-secret@host/0 failed for token=secret-token"
            ),
        )
        with self.assertRaises(QueueBackendError) as caught:
            self.queue.enqueue(
                make_task(
                    "t1",
                    payload={"token": "secret-token"},
                    idempotency_key="idem",
                )
            )
        error = caught.exception
        self.assertEqual(error.code, "QUEUE_BACKEND_ERROR")
        self.assertEqual(error.operation, "xadd")
        self.assertEqual(error.error_type, "RuntimeError")
        self.assertEqual(
            dict(error.details),
            {"operation": "xadd", "error_type": "RuntimeError"},
        )
        rendered = f"{error} {error.details}"
        self.assertNotIn("super-secret", rendered)
        self.assertNotIn("secret-token", rendered)
        self.assertNotIn("redis://", rendered)
        self.assertEqual(self.fake.strings, {})
        self.assertIn("DELETE", self.fake.command_names())

        self.fake.commands.clear()
        retried = self.queue.enqueue(
            make_task("t1", payload={"token": "secret-token"}, idempotency_key="idem")
        )
        self.assertFalse(retried.duplicate)
        self.assertEqual(len(self.fake.commands_named("XADD")), 1)

    def test_busygroup_is_ignored_when_group_already_exists(self) -> None:
        self.queue.enqueue(make_task("t1"))
        self.assertEqual(len(self.fake.commands_named("XGROUP CREATE")), 1)
        fresh = RedisStreamsQueue(
            self.fake,
            stream="ff:q",
            group="workers",
            consumer="w2",
            clock=self.clock,
        )
        claimed = fresh.dequeue()
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertEqual(claimed.task.task_id, "t1")
        self.assertGreaterEqual(len(self.fake.commands_named("XGROUP CREATE")), 2)

    def test_ack_on_missing_group_returns_false(self) -> None:
        queue = RedisStreamsQueue(
            self.fake,
            stream="missing",
            group="nope",
            clock=self.clock,
        )
        self.assertFalse(queue.ack("0|1-0|1"))
        self.assertFalse(queue.nack("0|1-0|1", error="x"))

    def test_lazy_factory_uses_injected_factory_and_redacts_errors(self) -> None:
        created_urls: list[str] = []

        def factory(url: str) -> FakeRedis:
            created_urls.append(url)
            return self.fake

        queue = redis_streams_queue_from_url(
            "redis://localhost:6379/0",
            redis_factory=factory,
            stream="ff:q",
            group="workers",
            clock=self.clock,
        )
        self.assertEqual(created_urls, ["redis://localhost:6379/0"])
        self.assertIsInstance(queue, RedisStreamsQueue)
        queue.enqueue(make_task("t1"))
        self.assertEqual(queue.dequeue().task.task_id, "t1")  # type: ignore[union-attr]

        def failing_factory(url: str) -> Any:
            raise RuntimeError(f"cannot connect to {url} password=top-secret")

        with self.assertRaises(QueueBackendError) as caught:
            redis_streams_queue_from_url(
                "redis://user:top-secret@localhost:6379/0",
                redis_factory=failing_factory,
            )
        self.assertEqual(caught.exception.operation, "create_redis_client")
        self.assertNotIn("top-secret", str(caught.exception))
        with self.assertRaises(QueueValidationError):
            redis_streams_queue_from_url("  ", redis_factory=factory)

    def test_defaults_match_constants(self) -> None:
        self.assertEqual(DEFAULT_REDIS_STREAM, "flowforge:queue")
        self.assertEqual(DEFAULT_CONSUMER_GROUP, "flowforge-workers")
        self.assertEqual(self.queue.stream, "ff:q")
        self.assertEqual(self.queue.group, "workers")
        self.assertEqual(self.queue.visibility_timeout, timedelta(seconds=60))
        self.assertEqual(self.queue.idempotency_window, timedelta(seconds=30))


if __name__ == "__main__":
    unittest.main()

"""Hexagonal queue and Redis Streams client protocols."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from .models import ClaimedTask, DeadLetter, Duration, EnqueueResult, QueueTask


@runtime_checkable
class TaskQueue(Protocol):
    """Unified task queue port used by producers and workers.

    Implementations provide priority/FIFO ordering, delayed delivery,
    optional idempotency-key deduplication, visibility-timeout leases,
    acknowledgement/negative-acknowledgement with retry backoff, and
    dead-letter inspection/redelivery.
    """

    def enqueue(
        self,
        task: QueueTask,
        *,
        delay: Duration = 0.0,
    ) -> EnqueueResult:
        """Persist *task* and return the stored snapshot and duplicate flag."""

    def claim(
        self,
        *,
        limit: int = 1,
        visibility_timeout: Duration | None = None,
        consumer: str | None = None,
    ) -> list[ClaimedTask]:
        """Lease up to *limit* available tasks to a worker."""

    def dequeue(
        self,
        *,
        visibility_timeout: Duration | None = None,
        consumer: str | None = None,
    ) -> ClaimedTask | None:
        """Lease the single highest-priority available task, if any."""

    def ack(self, target: ClaimedTask | str) -> bool:
        """Acknowledge an active claim and return whether it was accepted."""

    def nack(
        self,
        target: ClaimedTask | str,
        *,
        error: str | None = None,
        delay: Duration | None = None,
    ) -> bool:
        """Reject a claim, requeue with backoff, or dead-letter at the limit."""

    def dead_letters(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[DeadLetter]:
        """Return a page of dead-lettered tasks in failure order."""

    def redeliver(
        self,
        letter_id: str,
        *,
        priority: int | None = None,
        delay: Duration = 0.0,
    ) -> QueueTask:
        """Move a dead letter back into the queue with a fresh retry budget."""


@runtime_checkable
class RedisStreamsClient(Protocol):
    """Duck-typed subset of redis-py commands used by ``RedisStreamsQueue``.

    The signatures intentionally match redis-py (return values may be bytes
    or strings and are normalized by the adapter). ``RedisStreamsQueue`` also
    accepts an extended ``xpending`` method when ``xpending_range`` is absent.
    """

    def xadd(
        self,
        name: str,
        fields: Mapping[str, str],
        id: str = "*",
        maxlen: int | None = None,
        approximate: bool = True,
    ) -> Any: ...

    def xgroup_create(
        self,
        name: str,
        groupname: str,
        id: str = "0",
        mkstream: bool = True,
    ) -> Any: ...

    def xreadgroup(
        self,
        groupname: str,
        consumername: str,
        streams: Mapping[str, str],
        count: int | None = None,
        block: int | None = None,
    ) -> Any: ...

    def xack(self, name: str, groupname: str, *ids: str) -> Any: ...

    def xpending_range(
        self,
        name: str,
        groupname: str,
        min: str,
        max: str,
        count: int,
        consumername: str | None = None,
        idle: int | None = None,
    ) -> Any: ...

    def xclaim(
        self,
        name: str,
        groupname: str,
        consumername: str,
        min_idle_time: int,
        message_ids: Sequence[str],
        idle: int | None = None,
        retrycount: int | None = None,
        force: bool = False,
        justid: bool = False,
    ) -> Any: ...

    def xrange(
        self,
        name: str,
        min: str = "-",
        max: str = "+",
        count: int | None = None,
    ) -> Any: ...

    def xdel(self, name: str, *ids: str) -> Any: ...

    def zadd(self, name: str, mapping: Mapping[str, float]) -> Any: ...

    def zrem(self, name: str, *members: str) -> Any: ...

    def zrangebyscore(
        self,
        name: str,
        min: float | str,
        max: float | str,
        start: int | None = None,
        num: int | None = None,
    ) -> Any: ...

    def zrevrange(
        self,
        name: str,
        start: int,
        end: int,
        withscores: bool = False,
    ) -> Any: ...

    def set(
        self,
        name: str,
        value: str,
        *,
        ex: int | None = None,
        px: int | None = None,
        nx: bool = False,
        xx: bool = False,
    ) -> Any: ...

    def get(self, name: str) -> Any: ...

    def delete(self, *names: str) -> Any: ...


__all__ = [
    "RedisStreamsClient",
    "TaskQueue",
]

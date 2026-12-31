"""Thread-safe publish/subscribe hub with replay history and backpressure."""

from __future__ import annotations

import math
import queue
import threading
import time
from collections import deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .events import (
    HEARTBEAT,
    EventValidationError,
    RunEvent,
    RunEventType,
    StreamingError,
    validate_seq,
    validate_timestamp,
)


class HubClosedError(StreamingError, RuntimeError):
    """Raised when operations target a closed event hub."""


class SubscriptionClosed(StreamingError, RuntimeError):
    """Raised when reading from a closed or disconnected subscription."""


class SlowConsumerPolicy(StrEnum):
    DROP_OLDEST = "drop_oldest"
    DISCONNECT = "disconnect"
    BLOCK_TIMEOUT = "block_timeout"


_POLICY_ALIASES = {
    "drop_oldest": SlowConsumerPolicy.DROP_OLDEST,
    "drop": SlowConsumerPolicy.DROP_OLDEST,
    "disconnect": SlowConsumerPolicy.DISCONNECT,
    "block_timeout": SlowConsumerPolicy.BLOCK_TIMEOUT,
    "block": SlowConsumerPolicy.BLOCK_TIMEOUT,
}

_SENTINEL = object()


def _validate_policy(value: SlowConsumerPolicy | str) -> SlowConsumerPolicy:
    if isinstance(value, SlowConsumerPolicy):
        return value
    if isinstance(value, str) and value in _POLICY_ALIASES:
        return _POLICY_ALIASES[value]
    raise EventValidationError(
        "slow consumer policy must be 'drop_oldest', 'disconnect', or 'block_timeout'"
    )


def _positive_int(value: object, name: str, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < (0 if allow_zero else 1):
        raise EventValidationError(
            f"{name} must be {'non-negative' if allow_zero else 'positive'} integer"
        )
    return value


def _positive_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EventValidationError(f"{name} must be a finite positive number")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise EventValidationError(f"{name} must be a finite positive number")
    return number


def _nonnegative_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EventValidationError(f"{name} must be a finite non-negative number")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise EventValidationError(f"{name} must be a finite non-negative number")
    return number


def _make_clock(clock: Any) -> Any:
    if clock is None:
        return time.monotonic
    if callable(clock):
        return clock
    for name in ("now", "monotonic", "time"):
        candidate = getattr(clock, name, None)
        if callable(candidate):
            return candidate
    raise TypeError("clock must be callable or expose now()/monotonic()/time()")


@dataclass(frozen=True)
class HubStats:
    published: int
    delivered: int
    dropped: int
    heartbeats: int
    active_subscriptions: int
    history_runs: int


class Subscription:
    """A bounded event subscription handle returned by :meth:`EventHub.subscribe`."""

    def __init__(
        self,
        hub: EventHub,
        run_id: str | None,
        *,
        max_queue_size: int,
        policy: SlowConsumerPolicy,
        block_timeout: float,
    ) -> None:
        self._hub = hub
        self.run_id = run_id
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=max_queue_size)
        self._policy = policy
        self._block_timeout = block_timeout
        self._lock = threading.RLock()
        self._closed = False
        self._disconnected = False
        self._dropped = 0
        self._delivered = 0
        self._unsubscribed = False

    @property
    def queue(self) -> queue.Queue[Any]:
        return self._queue

    @property
    def max_queue_size(self) -> int:
        return self._queue.maxsize

    @property
    def policy(self) -> SlowConsumerPolicy:
        return self._policy

    @property
    def dropped(self) -> int:
        return self._dropped

    @property
    def delivered(self) -> int:
        return self._delivered

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def disconnected(self) -> bool:
        return self._disconnected

    @property
    def active(self) -> bool:
        return not self._closed and not self._unsubscribed

    @property
    def pending(self) -> int:
        return self._queue.qsize()

    def _offer(self, event: RunEvent) -> bool:
        drops = 0
        removed = False
        accepted = False
        if self._policy is SlowConsumerPolicy.BLOCK_TIMEOUT:
            with self._lock:
                if self._closed or self._disconnected:
                    return False
                try:
                    self._queue.put_nowait(event)
                    return True
                except queue.Full:
                    pass
            try:
                self._queue.put(event, timeout=self._block_timeout)
            except queue.Full:
                with self._lock:
                    if self._closed or self._disconnected:
                        return False
                    self._dropped += 1
                self._hub._record_drops(1)
                return False
            return True
        with self._lock:
            if self._closed or self._disconnected:
                return False
            if self._policy is SlowConsumerPolicy.DROP_OLDEST:
                try:
                    self._queue.put_nowait(event)
                    return True
                except queue.Full:
                    try:
                        self._queue.get_nowait()
                    except queue.Empty:
                        pass
                    drops += 1
                    try:
                        self._queue.put_nowait(event)
                        accepted = True
                    except queue.Full:
                        drops += 1
            else:
                try:
                    self._queue.put_nowait(event)
                    accepted = True
                except queue.Full:
                    drops += 1
                    self._disconnect_locked(clear=True)
                    removed = True
            self._dropped += drops
        if drops:
            self._hub._record_drops(drops)
        if removed:
            self._hub._remove_subscription(self)
        return accepted

    def _disconnect_locked(self, *, clear: bool) -> None:
        if self._disconnected:
            return
        self._disconnected = True
        self._closed = True
        self._unsubscribed = True
        if clear:
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
        try:
            self._queue.put_nowait(_SENTINEL)
        except queue.Full:
            pass

    def unsubscribe(self) -> None:
        with self._lock:
            if self._unsubscribed:
                return
            self._unsubscribed = True
            self._closed = True
            try:
                self._queue.put_nowait(_SENTINEL)
            except queue.Full:
                pass
        self._hub._remove_subscription(self)

    close = unsubscribe

    def get(self, timeout: float | None = None) -> RunEvent:
        """Return the next event or raise ``queue.Empty``/``SubscriptionClosed``."""

        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._lock:
                if self._closed and self._queue.empty():
                    raise SubscriptionClosed("subscription is closed")
            if deadline is None:
                wait: float | None = None
            else:
                wait = max(0.0, deadline - time.monotonic())
            try:
                item = self._queue.get(timeout=wait)
            except queue.Empty:
                with self._lock:
                    if self._closed:
                        raise SubscriptionClosed("subscription is closed") from None
                raise
            if item is _SENTINEL:
                with self._lock:
                    if self._queue.empty():
                        raise SubscriptionClosed("subscription is closed")
                continue
            with self._lock:
                self._delivered += 1
            return item

    def next_event(self, timeout: float | None = None) -> RunEvent | None:
        """Return the next event, or ``None`` on timeout or closure."""

        try:
            return self.get(timeout=timeout)
        except (queue.Empty, SubscriptionClosed):
            return None

    def __iter__(self) -> Iterator[RunEvent]:
        while True:
            try:
                yield self.get()
            except SubscriptionClosed:
                return

    def __enter__(self) -> Subscription:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.unsubscribe()


class EventHub:
    """In-process run event bus with per-run replay history and backpressure."""

    def __init__(
        self,
        *,
        clock: Any = None,
        history_size: int = 64,
        max_queue_size: int = 32,
        slow_consumer_policy: SlowConsumerPolicy | str = SlowConsumerPolicy.DROP_OLDEST,
        block_timeout: float = 0.05,
        heartbeat_interval: float | None = None,
    ) -> None:
        self._clock = _make_clock(clock)
        self._history_size = _positive_int(history_size, "history_size", allow_zero=True)
        self._max_queue_size = _positive_int(max_queue_size, "max_queue_size")
        self._policy = _validate_policy(slow_consumer_policy)
        self._block_timeout = _nonnegative_number(block_timeout, "block_timeout")
        self._heartbeat_interval = (
            None if heartbeat_interval is None else _positive_number(heartbeat_interval, "heartbeat_interval")
        )
        self._lock = threading.RLock()
        self._subscriptions: set[Subscription] = set()
        self._history: dict[str, deque[tuple[int, RunEvent]]] = {}
        self._last_seq: dict[str, int] = {}
        self._last_heartbeat: dict[str, float] = {}
        self._order = 0
        self._published = 0
        self._delivered = 0
        self._dropped = 0
        self._heartbeats = 0
        self._closed = False

    @property
    def clock(self) -> Any:
        return self._clock

    @property
    def history_size(self) -> int:
        return self._history_size

    @property
    def max_queue_size(self) -> int:
        return self._max_queue_size

    @property
    def policy(self) -> SlowConsumerPolicy:
        return self._policy

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._dropped

    @property
    def closed(self) -> bool:
        return self._closed

    def _now(self) -> float:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise EventValidationError("clock must return a numeric timestamp")
        return validate_timestamp(value)

    def _record_drops(self, count: int) -> None:
        with self._lock:
            self._dropped += count

    def _remove_subscription(self, subscription: Subscription) -> None:
        with self._lock:
            self._subscriptions.discard(subscription)

    def next_seq(self, run_id: str) -> int:
        if not isinstance(run_id, str) or not run_id:
            raise EventValidationError("run_id must be a non-empty string")
        with self._lock:
            return self._last_seq.get(run_id, 0) + 1

    def publish(
        self,
        event: RunEvent | Mapping[str, Any] | str,
        event_type: RunEventType | str | None = None,
        payload: Mapping[str, Any] | None = None,
        *,
        node_id: str | None = None,
        ts: float | None = None,
        seq: int | None = None,
    ) -> RunEvent:
        """Publish an event and return the normalized event."""

        if isinstance(event, Mapping):
            item = RunEvent.from_dict(event)
        elif isinstance(event, str):
            if event_type is None:
                raise EventValidationError("event_type is required when publishing by run_id")
            with self._lock:
                if self._closed:
                    raise HubClosedError("event hub is closed")
                resolved_seq = self._last_seq.get(event, 0) + 1 if seq is None else validate_seq(seq)
                resolved_ts = self._now() if ts is None else validate_timestamp(ts)
                item = RunEvent(
                    run_id=event,
                    seq=resolved_seq,
                    type=event_type,
                    ts=resolved_ts,
                    node_id=node_id,
                    payload={} if payload is None else payload,
                )
                return self._publish_locked(item)
        elif isinstance(event, RunEvent):
            item = event
        else:
            raise EventValidationError("event must be a RunEvent, mapping, or run_id string")

        with self._lock:
            if self._closed:
                raise HubClosedError("event hub is closed")
            return self._publish_locked(item)

    def emit(
        self,
        run_id: str,
        event_type: RunEventType | str,
        payload: Mapping[str, Any] | None = None,
        *,
        node_id: str | None = None,
        ts: float | None = None,
        seq: int | None = None,
    ) -> RunEvent:
        return self.publish(run_id, event_type, payload, node_id=node_id, ts=ts, seq=seq)

    def _publish_locked(self, event: RunEvent) -> RunEvent:
        previous = self._last_seq.get(event.run_id, 0)
        if event.seq <= previous:
            raise EventValidationError(
                f"seq for run {event.run_id!r} must increase: got {event.seq}, previous {previous}"
            )
        self._last_seq[event.run_id] = event.seq
        self._order += 1
        if self._history_size:
            entries = self._history.get(event.run_id)
            if entries is None:
                entries = deque(maxlen=self._history_size)
                self._history[event.run_id] = entries
            entries.append((self._order, event))
        self._last_heartbeat.setdefault(event.run_id, event.ts if event.ts else self._now())
        self._published += 1
        for subscription in list(self._subscriptions):
            if subscription.run_id is not None and subscription.run_id != event.run_id:
                continue
            if subscription._offer(event):
                self._delivered += 1
        return event

    def subscribe(
        self,
        run_id: str | None = None,
        *,
        from_seq: int | None = None,
        max_queue_size: int | None = None,
        slow_consumer_policy: SlowConsumerPolicy | str | None = None,
        block_timeout: float | None = None,
    ) -> Subscription:
        if run_id == "*":
            run_id = None
        if run_id is not None and (not isinstance(run_id, str) or not run_id):
            raise EventValidationError("run_id must be a non-empty string or None")
        if from_seq is not None and (
            isinstance(from_seq, bool) or not isinstance(from_seq, int) or from_seq < 0
        ):
            raise EventValidationError("from_seq must be a non-negative integer")
        size = self._max_queue_size if max_queue_size is None else _positive_int(max_queue_size, "max_queue_size")
        policy = self._policy if slow_consumer_policy is None else _validate_policy(slow_consumer_policy)
        timeout = self._block_timeout if block_timeout is None else _nonnegative_number(block_timeout, "block_timeout")
        subscription = Subscription(
            self,
            run_id,
            max_queue_size=size,
            policy=policy,
            block_timeout=timeout,
        )
        with self._lock:
            if self._closed:
                raise HubClosedError("event hub is closed")
            replay = self._replay_locked(run_id, from_seq)
            self._subscriptions.add(subscription)
            for event in replay:
                if subscription._offer(event):
                    self._delivered += 1
                elif not subscription.active:
                    break
        return subscription

    def _replay_locked(self, run_id: str | None, from_seq: int | None) -> list[RunEvent]:
        if from_seq is None:
            return []
        if run_id is not None:
            entries = self._history.get(run_id, ())
            return [event for _order, event in entries if event.seq >= from_seq]
        merged = [
            (order, event)
            for entries in self._history.values()
            for order, event in entries
            if event.seq >= from_seq
        ]
        merged.sort(key=lambda item: item[0])
        return [event for _order, event in merged]

    def history(self, run_id: str) -> tuple[RunEvent, ...]:
        with self._lock:
            return tuple(event for _order, event in self._history.get(run_id, ()))

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "published": self._published,
                "delivered": self._delivered,
                "dropped": self._dropped,
                "heartbeats": self._heartbeats,
                "active_subscriptions": len(self._subscriptions),
                "history_runs": len(self._history),
            }

    def backpressure_stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "dropped": self._dropped,
                "active_subscriptions": len(self._subscriptions),
                "pending": sum(item.pending for item in self._subscriptions),
            }

    def heartbeat(self, run_id: str, *, now: float | None = None) -> RunEvent:
        if not isinstance(run_id, str) or not run_id:
            raise EventValidationError("run_id must be a non-empty string")
        with self._lock:
            if self._closed:
                raise HubClosedError("event hub is closed")
            ts = self._now() if now is None else validate_timestamp(now)
            event = RunEvent(
                run_id=run_id,
                seq=self._last_seq.get(run_id, 0) + 1,
                type=HEARTBEAT,
                ts=ts,
            )
            self._heartbeats += 1
            published = self._publish_locked(event)
            self._last_heartbeat[run_id] = ts
            return published

    def tick(self, *, now: float | None = None, run_ids: tuple[str, ...] | None = None) -> list[RunEvent]:
        """Generate heartbeat events for runs whose interval elapsed on the injected clock."""

        if self._heartbeat_interval is None:
            return []
        current = self._now() if now is None else validate_timestamp(now)
        with self._lock:
            if self._closed:
                raise HubClosedError("event hub is closed")
            selected = sorted(self._last_seq) if run_ids is None else sorted(set(run_ids))
            generated: list[RunEvent] = []
            for run_id in selected:
                last = self._last_heartbeat.get(run_id, current)
                if current - last < self._heartbeat_interval:
                    continue
                event = RunEvent(
                    run_id=run_id,
                    seq=self._last_seq.get(run_id, 0) + 1,
                    type=HEARTBEAT,
                    ts=current,
                )
                self._heartbeats += 1
                generated.append(self._publish_locked(event))
                self._last_heartbeat[run_id] = current
            return generated

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscriptions = list(self._subscriptions)
            self._subscriptions.clear()
            for subscription in subscriptions:
                with subscription._lock:
                    subscription._disconnect_locked(clear=False)

    def __enter__(self) -> EventHub:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


__all__ = [
    "EventHub",
    "HubClosedError",
    "HubStats",
    "SlowConsumerPolicy",
    "Subscription",
    "SubscriptionClosed",
]

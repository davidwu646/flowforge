"""Redis publish/subscribe helpers with JSON envelopes and subscriptions."""

from __future__ import annotations

import json
import math
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .errors import RedisPubSubError, RedisValidationError
from .redis_client import RedisClient, RedisNamespace, validate_key_segment

DEFAULT_CHANNEL_DOMAIN = "events"
HEARTBEAT_TYPES = frozenset({"heartbeat", "ping", "pong"})

Clock = Callable[[], float]
MessageSource = Iterable[Any] | Callable[[], Iterable[Any]]


def _utc_now() -> float:
    return time.time()


def _decode(raw: Any) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8")
    if isinstance(raw, str):
        return raw
    return str(raw)


def _extract_field(item: Any, names: Sequence[str], default: Any = None) -> Any:
    if isinstance(item, Mapping):
        for name in names:
            if name in item:
                return item[name]
        return default
    for name in names:
        if hasattr(item, name):
            return getattr(item, name)
    return default


@dataclass(frozen=True, slots=True)
class PubSubMessage:
    """Decoded event envelope received from a Redis channel."""

    id: str
    ts: float
    type: str
    payload: dict[str, Any]
    channel: str | None = None
    pattern: str | None = None
    raw_envelope: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data = dict(self.payload)
        return {
            "id": self.id,
            "ts": self.ts,
            "type": self.type,
            "payload": data,
        }


@dataclass(frozen=True, slots=True)
class PublishResult:
    """Result of publishing a JSON envelope."""

    channel: str
    envelope: dict[str, Any]
    receivers: int

    @property
    def message_id(self) -> str:
        return str(self.envelope["id"])


def build_envelope(
    event_type: str,
    payload: Mapping[str, Any] | None = None,
    *,
    message_id: str | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    """Build a JSON-compatible ``{id, ts, type, payload}`` envelope."""

    if not isinstance(event_type, str) or not event_type.strip():
        raise RedisValidationError(
            "event type must be a non-empty string",
            details={"field": "type", "value": repr(event_type)},
        )
    if payload is None:
        body: dict[str, Any] = {}
    elif isinstance(payload, Mapping):
        body = dict(payload)
    else:
        raise RedisValidationError(
            "payload must be a mapping",
            details={"field": "payload", "value_type": type(payload).__name__},
        )
    identifier = uuid.uuid4().hex if message_id is None else message_id
    if not isinstance(identifier, str) or not identifier.strip():
        raise RedisValidationError("message_id must be a non-empty string")
    timestamp = _utc_now() if ts is None else ts
    if (
        isinstance(timestamp, bool)
        or not isinstance(timestamp, (int, float))
        or not math.isfinite(float(timestamp))
    ):
        raise RedisValidationError("ts must be a finite number")
    try:
        copied_body = json.loads(
            json.dumps(
                body,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        )
    except (TypeError, ValueError) as exc:
        raise RedisValidationError(
            "envelope must be JSON-serializable",
            details={"field": "payload"},
        ) from exc
    envelope = {
        "id": identifier,
        "ts": float(timestamp),
        "type": event_type.strip(),
        "payload": copied_body,
    }
    return envelope


def encode_envelope(envelope: Mapping[str, Any]) -> str:
    """Serialize an envelope with deterministic formatting."""

    try:
        return json.dumps(
            dict(envelope),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise RedisPubSubError(
            "message envelope must be JSON-serializable",
            details={"value_type": type(envelope).__name__},
        ) from exc


def decode_envelope(raw: Any, *, channel: str | None = None) -> dict[str, Any]:
    """Decode and validate a JSON envelope."""

    if isinstance(raw, Mapping):
        parsed: Any = dict(raw)
    else:
        text = _decode(raw)
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RedisPubSubError(
                "received Redis pub/sub message is not valid JSON",
                details={"channel": channel, "error": str(exc)},
            ) from exc
    if not isinstance(parsed, dict):
        raise RedisPubSubError(
            "message envelope must be a JSON object",
            details={"channel": channel, "value_type": type(parsed).__name__},
        )
    for field in ("id", "ts", "type", "payload"):
        if field not in parsed:
            raise RedisPubSubError(
                f"message envelope is missing {field!r}",
                details={"channel": channel, "field": field},
            )
    if not isinstance(parsed["id"], str) or not parsed["id"]:
        raise RedisPubSubError("message envelope id must be a string")
    if isinstance(parsed["ts"], bool) or not isinstance(parsed["ts"], (int, float)):
        raise RedisPubSubError("message envelope ts must be a number")
    if not math.isfinite(float(parsed["ts"])):
        raise RedisPubSubError("message envelope ts must be finite")
    if not isinstance(parsed["type"], str) or not parsed["type"]:
        raise RedisPubSubError("message envelope type must be a string")
    if not isinstance(parsed["payload"], dict):
        raise RedisPubSubError("message envelope payload must be an object")
    return parsed


def is_heartbeat(item: Mapping[str, Any] | PubSubMessage) -> bool:
    """Return whether an envelope is a heartbeat/ping control message."""

    message_type = item.type if isinstance(item, PubSubMessage) else item.get("type")
    return isinstance(message_type, str) and message_type.strip().lower() in HEARTBEAT_TYPES


def psubscribe_args(channels: Sequence[str]) -> tuple[str, ...]:
    """Validate and return raw psubscribe pattern arguments.

    The function intentionally returns positional pattern strings so callers
    can pass ``client.psubscribe(*psubscribe_args(patterns))`` to redis-py.
    """

    if isinstance(channels, (str, bytes)):
        raise RedisValidationError("channels must be a sequence of patterns")
    result: list[str] = []
    for pattern in channels:
        if not isinstance(pattern, str) or not pattern.strip():
            raise RedisValidationError(
                "subscription pattern must be a non-empty string",
                details={"field": "pattern", "value": repr(pattern)},
            )
        result.append(pattern.strip())
    return tuple(result)


def parse_pubsub_message(
    item: Any,
    *,
    default_channel: str | None = None,
    filter_heartbeats: bool = True,
) -> PubSubMessage | None:
    """Normalize common pub/sub message shapes into a :class:`PubSubMessage`."""

    item_type = _extract_field(item, ("type", "kind"))
    if isinstance(item_type, str) and item_type.lower() in {"subscribe", "psubscribe", "unsubscribe"}:
        return None
    if isinstance(item, Mapping) and all(
        field in item for field in ("id", "ts", "type", "payload")
    ):
        data: Any = item
    else:
        data = _extract_field(item, ("data", "message", "payload"))
        if data is None:
            data = item
    if isinstance(data, Mapping) and not ("id" in data and "ts" in data):
        data = _extract_field(data, ("data",), data)
    envelope = decode_envelope(data, channel=default_channel)
    channel = _extract_field(item, ("channel",), default_channel)
    pattern = _extract_field(item, ("pattern",))
    message = PubSubMessage(
        id=envelope["id"],
        ts=float(envelope["ts"]),
        type=envelope["type"],
        payload=dict(envelope["payload"]),
        channel=_decode(channel) if channel is not None else None,
        pattern=_decode(pattern) if pattern is not None else None,
        raw_envelope=envelope,
    )
    if filter_heartbeats and is_heartbeat(message):
        return None
    return message


class Subscription(Iterator[PubSubMessage]):
    """Iterator over a Redis pub/sub message source."""

    def __init__(
        self,
        source: MessageSource,
        *,
        channel: str | None = None,
        filter_heartbeats: bool = True,
        raw_channel: str | None = None,
    ) -> None:
        if isinstance(source, (str, bytes)) or (
            not callable(source) and not hasattr(source, "__iter__")
        ):
            raise RedisValidationError("source must be an iterable or callable")
        self._source = source
        self.channel = channel
        self.raw_channel = raw_channel
        self.filter_heartbeats = filter_heartbeats
        self._iterator: Iterator[Any] | None = None

    def _messages(self) -> Iterator[Any]:
        source = self._source() if callable(self._source) else self._source
        if (
            source is None
            or isinstance(source, (str, bytes))
            or not hasattr(source, "__iter__")
        ):
            raise RedisPubSubError("message source must yield messages")
        return iter(source)

    def __iter__(self) -> Subscription:
        if self._iterator is None:
            self._iterator = self._messages()
        return self

    def __next__(self) -> PubSubMessage:
        if self._iterator is None:
            self._iterator = self._messages()
        while True:
            item = next(self._iterator)
            message = parse_pubsub_message(
                item,
                default_channel=self.channel,
                filter_heartbeats=self.filter_heartbeats,
            )
            if message is not None:
                return message

    def close(self) -> None:
        iterator = self._iterator
        close = getattr(iterator, "close", None)
        if callable(close):
            close()
        self._iterator = None


class RedisPubSub:
    """Publish and subscribe to namespaced FlowForge JSON events."""

    def __init__(
        self,
        client: RedisClient,
        *,
        namespace: str | RedisNamespace = "flowforge",
        domain: str = DEFAULT_CHANNEL_DOMAIN,
    ) -> None:
        if client is None:
            raise RedisValidationError("client must not be None")
        self._client = client
        self._namespace = (
            namespace if isinstance(namespace, RedisNamespace) else RedisNamespace(namespace)
        )
        self._domain = validate_key_segment(domain, field_name="domain")

    def channel(self, name: str) -> str:
        return self._namespace.key(self._domain, name)

    channel_name = channel

    def publish(
        self,
        channel: str,
        payload: Mapping[str, Any] | None = None,
        *,
        event_type: str = "event",
        type: str | None = None,
        message_id: str | None = None,
        ts: float | None = None,
    ) -> PublishResult:
        """Publish a JSON envelope and return its receiver count."""

        resolved_type = event_type if type is None else type
        target = self.channel(channel)
        envelope = build_envelope(
            resolved_type,
            payload,
            message_id=message_id,
            ts=ts,
        )
        raw = self._client.publish(target, encode_envelope(envelope))
        try:
            receivers = int(raw or 0)
        except (TypeError, ValueError):
            receivers = 0
        return PublishResult(channel=target, envelope=envelope, receivers=receivers)

    def publish_message(self, channel: str, message: Mapping[str, Any]) -> PublishResult:
        """Publish an already-built envelope after validation."""

        target = self.channel(channel)
        envelope = decode_envelope(encode_envelope(message), channel=target)
        raw = self._client.publish(target, encode_envelope(envelope))
        return PublishResult(channel=target, envelope=envelope, receivers=int(raw or 0))

    def subscribe(
        self,
        channel: str,
        *,
        source: MessageSource | None = None,
        filter_heartbeats: bool = True,
    ) -> Subscription:
        """Create a :class:`Subscription` using an injected or Redis source."""

        target = self.channel(channel)
        if source is None:
            pubsub = self._client.subscribe(target)
            if callable(getattr(pubsub, "listen", None)):
                source = pubsub.listen
            elif hasattr(pubsub, "__iter__"):
                source = pubsub
            else:
                source = pubsub
        return Subscription(
            source,
            channel=self._domain,
            raw_channel=target,
            filter_heartbeats=filter_heartbeats,
        )

    def psubscribe(
        self,
        patterns: Sequence[str],
        *,
        source: MessageSource | None = None,
        filter_heartbeats: bool = True,
    ) -> Subscription:
        """Create a pattern subscription using raw positional arguments."""

        validated = psubscribe_args(patterns)
        if source is None:
            pubsub = self._client.psubscribe(*validated)
            if callable(getattr(pubsub, "listen", None)):
                source = pubsub.listen
            elif hasattr(pubsub, "__iter__"):
                source = pubsub
            else:
                source = pubsub
        return Subscription(
            source,
            channel=self._domain,
            filter_heartbeats=filter_heartbeats,
        )


__all__ = [
    "DEFAULT_CHANNEL_DOMAIN",
    "HEARTBEAT_TYPES",
    "PublishResult",
    "PubSubMessage",
    "RedisPubSub",
    "Subscription",
    "build_envelope",
    "decode_envelope",
    "encode_envelope",
    "is_heartbeat",
    "parse_pubsub_message",
    "psubscribe_args",
]

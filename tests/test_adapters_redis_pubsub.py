"""Tests for Redis pub/sub envelopes, subscriptions, and pattern helpers."""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from flowforge.adapters import (
    HEARTBEAT_TYPES,
    PubSubMessage,
    RedisPubSub,
    RedisPubSubError,
    RedisValidationError,
    Subscription,
    build_envelope,
    decode_envelope,
    encode_envelope,
    is_heartbeat,
    parse_pubsub_message,
    psubscribe_args,
)
from tests.fake_redis import FakeRedis


def raw_message(channel="flowforge:events:orders", pattern=None, **fields):
    envelope = {
        "id": fields.pop("id", "m-1"),
        "ts": fields.pop("ts", 123.5),
        "type": fields.pop("type", "order.created"),
        "payload": fields.pop("payload", {"order_id": "o-1"}),
    }
    return {"type": "message", "channel": channel, "pattern": pattern, "data": json.dumps(envelope)}


class EnvelopeTests(unittest.TestCase):
    def test_build_envelope_shape(self):
        envelope = build_envelope("job.done", {"id": 1}, message_id="m1", ts=10)
        self.assertEqual(envelope, {
            "id": "m1", "ts": 10.0, "type": "job.done", "payload": {"id": 1}
        })

    def test_build_envelope_generates_id_and_timestamp(self):
        envelope = build_envelope("ping")
        self.assertIsInstance(envelope["id"], str)
        self.assertGreater(len(envelope["id"]), 8)
        self.assertIsInstance(envelope["ts"], float)
        self.assertEqual(envelope["payload"], {})

    def test_build_envelope_copies_payload(self):
        source = {"nested": {"x": 1}}
        envelope = build_envelope("e", source)
        source["nested"]["x"] = 2
        self.assertEqual(envelope["payload"]["nested"]["x"], 1)

    def test_build_envelope_rejects_invalid_type(self):
        with self.assertRaises(RedisValidationError):
            build_envelope("")
        with self.assertRaises(RedisValidationError):
            build_envelope(3)  # type: ignore[arg-type]

    def test_build_envelope_rejects_non_mapping_payload(self):
        with self.assertRaises(RedisValidationError):
            build_envelope("e", [1, 2])  # type: ignore[arg-type]

    def test_build_envelope_rejects_non_json_payload(self):
        with self.assertRaises(RedisValidationError):
            build_envelope("e", {"bad": object()})

    def test_build_envelope_rejects_invalid_id_and_ts(self):
        with self.assertRaises(RedisValidationError):
            build_envelope("e", message_id="")
        with self.assertRaises(RedisValidationError):
            build_envelope("e", ts=True)

    def test_encode_envelope_is_deterministic(self):
        encoded = encode_envelope({"b": 1, "a": 2})
        self.assertEqual(encoded, '{"a":2,"b":1}')
        self.assertEqual(encode_envelope({"a": 2, "b": 1}), encoded)

    def test_encode_envelope_rejects_unserializable(self):
        with self.assertRaises(RedisPubSubError):
            encode_envelope({"x": object()})

    def test_decode_envelope_accepts_bytes_and_strings(self):
        raw = encode_envelope(build_envelope("e", {"n": 1}, message_id="i", ts=1))
        self.assertEqual(decode_envelope(raw.encode()), decode_envelope(raw))

    def test_decode_envelope_rejects_bad_json(self):
        with self.assertRaises(RedisPubSubError):
            decode_envelope("{bad")

    def test_decode_envelope_rejects_non_object(self):
        with self.assertRaises(RedisPubSubError):
            decode_envelope("[]")

    def test_decode_envelope_requires_all_fields(self):
        for field in ("id", "ts", "type", "payload"):
            payload = {"id": "i", "ts": 1, "type": "e", "payload": {}}
            del payload[field]
            with self.subTest(field=field), self.assertRaises(RedisPubSubError):
                decode_envelope(json.dumps(payload))

    def test_decode_envelope_field_validation(self):
        for field, value in (("id", ""), ("ts", True), ("type", ""), ("payload", [])):
            payload = {"id": "i", "ts": 1, "type": "e", "payload": {}}
            payload[field] = value
            with self.subTest(field=field), self.assertRaises(RedisPubSubError):
                decode_envelope(json.dumps(payload))


class HeartbeatAndMessageTests(unittest.TestCase):
    def test_heartbeat_types(self):
        self.assertEqual(HEARTBEAT_TYPES, frozenset({"heartbeat", "ping", "pong"}))
        for kind in HEARTBEAT_TYPES:
            self.assertTrue(is_heartbeat({"type": kind}))
            self.assertTrue(is_heartbeat({"type": kind.upper()}))

    def test_non_heartbeat_type(self):
        self.assertFalse(is_heartbeat({"type": "event"}))
        self.assertFalse(is_heartbeat({}))
        self.assertFalse(is_heartbeat({"type": 1}))

    def test_heartbeat_pubsub_message(self):
        message = PubSubMessage("id", 1.0, "PING", {})
        self.assertTrue(is_heartbeat(message))
        self.assertFalse(is_heartbeat(PubSubMessage("id", 1.0, "event", {})))

    def test_parse_plain_message(self):
        message = parse_pubsub_message(raw_message())
        self.assertIsNotNone(message)
        assert message is not None
        self.assertEqual(message.id, "m-1")
        self.assertEqual(message.type, "order.created")
        self.assertEqual(message.payload, {"order_id": "o-1"})
        self.assertEqual(message.channel, "flowforge:events:orders")
        self.assertIsNone(message.pattern)

    def test_parse_message_filters_heartbeat(self):
        self.assertIsNone(parse_pubsub_message(raw_message(type="heartbeat")))

    def test_parse_message_can_keep_heartbeat(self):
        message = parse_pubsub_message(raw_message(type="ping"), filter_heartbeats=False)
        self.assertIsNotNone(message)
        assert message is not None
        self.assertEqual(message.type, "ping")

    def test_parse_ignores_subscription_ack(self):
        self.assertIsNone(parse_pubsub_message({"type": "subscribe"}))
        self.assertIsNone(parse_pubsub_message({"type": "psubscribe"}))

    def test_parse_object_message(self):
        item = SimpleNamespace(
            type="message",
            channel="ch",
            pattern=None,
            data=encode_envelope(build_envelope("e", {"x": 1}, message_id="i", ts=2)),
        )
        message = parse_pubsub_message(item)
        self.assertIsNotNone(message)
        assert message is not None
        self.assertEqual(message.channel, "ch")
        self.assertEqual(message.payload, {"x": 1})

    def test_parse_pattern_message_keeps_pattern(self):
        message = parse_pubsub_message(raw_message(channel="ch", pattern="flowforge:*"))
        self.assertIsNotNone(message)
        assert message is not None
        self.assertEqual(message.pattern, "flowforge:*")

    def test_parse_nested_data_wrapper(self):
        inner = encode_envelope(build_envelope("e", {}, message_id="i", ts=1))
        message = parse_pubsub_message({"type": "message", "data": {"data": inner}})
        self.assertIsNotNone(message)
        assert message is not None
        self.assertEqual(message.id, "i")

    def test_pubsub_message_to_dict(self):
        message = PubSubMessage("i", 1.0, "e", {"a": 1}, channel="ch")
        self.assertEqual(message.to_dict(), {
            "id": "i", "ts": 1.0, "type": "e", "payload": {"a": 1}
        })

    def test_parse_invalid_message_raises(self):
        with self.assertRaises(RedisPubSubError):
            parse_pubsub_message({"type": "message", "data": "{}"})

    def test_parse_bare_envelope_mapping(self):
        envelope = build_envelope("bare", {"x": 1}, message_id="bare-1", ts=4)
        message = parse_pubsub_message(envelope, default_channel="fallback")
        self.assertIsNotNone(message)
        assert message is not None
        self.assertEqual(message.payload, {"x": 1})
        self.assertEqual(message.channel, "fallback")

    def test_build_envelope_rejects_non_finite_ts(self):
        with self.assertRaises(RedisValidationError):
            build_envelope("e", ts=float("nan"))


class PsubscribeTests(unittest.TestCase):
    def test_psubscribe_args_strips_patterns(self):
        self.assertEqual(psubscribe_args([" a:* ", "b"]), ("a:*", "b"))

    def test_psubscribe_args_empty(self):
        self.assertEqual(psubscribe_args([]), ())

    def test_psubscribe_args_rejects_string(self):
        with self.assertRaises(RedisValidationError):
            psubscribe_args("abc")  # type: ignore[arg-type]

    def test_psubscribe_args_rejects_invalid_pattern(self):
        for patterns in ([""], ["  "], [1]):
            with self.subTest(patterns=patterns), self.assertRaises(RedisValidationError):
                psubscribe_args(patterns)  # type: ignore[list-item]


class SubscriptionTests(unittest.TestCase):
    def test_iterates_messages_and_filters_heartbeat(self):
        source = [
            raw_message(id="1"),
            raw_message(id="2", type="heartbeat"),
            raw_message(id="3", type="other"),
        ]
        subscription = Subscription(source)
        messages = list(subscription)
        self.assertEqual([message.id for message in messages], ["1", "3"])
        self.assertEqual([message.id for message in subscription], [])

    def test_subscription_source_callable_is_resolved_lazily(self):
        calls = []

        def source():
            calls.append(1)
            return [raw_message(id=str(len(calls)))]

        subscription = Subscription(source)
        self.assertEqual(calls, [])
        message = next(subscription)
        self.assertEqual(message.id, "1")
        self.assertEqual(calls, [1])

    def test_subscription_close_resets_iterator(self):
        subscription = Subscription([raw_message(id="1"), raw_message(id="2")])
        first = next(subscription)
        subscription.close()
        second = next(subscription)
        self.assertEqual((first.id, second.id), ("1", "1"))

    def test_subscription_rejects_bad_source(self):
        with self.assertRaises(RedisValidationError):
            Subscription(42)  # type: ignore[arg-type]
        with self.assertRaises(RedisValidationError):
            Subscription("abc")  # type: ignore[arg-type]

    def test_subscription_callable_returning_bad_source(self):
        subscription = Subscription(lambda: 42)
        with self.assertRaises(RedisPubSubError):
            next(subscription)

    def test_subscription_keeps_heartbeats_when_requested(self):
        subscription = Subscription([raw_message(type="ping")], filter_heartbeats=False)
        self.assertEqual(next(subscription).type, "ping")

    def test_subscription_default_channel(self):
        raw = raw_message()
        del raw["channel"]
        message = next(Subscription([raw], channel="fallback"))
        self.assertEqual(message.channel, "fallback")


class RedisPubSubTests(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis()
        self.pubsub = RedisPubSub(self.redis, namespace="ff", domain="events")

    def test_channel_is_namespaced(self):
        self.assertEqual(self.pubsub.channel("orders"), "ff:events:orders")
        self.assertEqual(self.pubsub.channel_name("orders"), "ff:events:orders")

    def test_publish_serializes_envelope(self):
        result = self.pubsub.publish(
            "orders",
            {"order_id": "o-1"},
            event_type="order.created",
            message_id="m1",
            ts=123,
        )
        self.assertEqual(result.channel, "ff:events:orders")
        self.assertEqual(result.receivers, 0)
        self.assertEqual(result.message_id, "m1")
        self.assertEqual(len(self.redis.published), 1)
        channel, raw = self.redis.published[0]
        self.assertEqual(channel, "ff:events:orders")
        self.assertEqual(json.loads(raw), {
            "id": "m1", "ts": 123.0, "type": "order.created", "payload": {"order_id": "o-1"}
        })

    def test_publish_returns_subscriber_count(self):
        self.redis.subscribe("ff:events:orders")
        result = self.pubsub.publish("orders", {"x": 1})
        self.assertEqual(result.receivers, 1)
        self.assertEqual(result.envelope["type"], "event")

    def test_publish_type_alias_overrides_default(self):
        result = self.pubsub.publish("orders", type="alias")
        self.assertEqual(result.envelope["type"], "alias")

    def test_publish_message_validates_and_publishes(self):
        envelope = build_envelope("custom", {"a": 1}, message_id="m2", ts=2)
        result = self.pubsub.publish_message("orders", envelope)
        self.assertEqual(result.message_id, "m2")

    def test_publish_message_rejects_invalid_envelope(self):
        with self.assertRaises(RedisPubSubError):
            self.pubsub.publish_message("orders", {"id": "x"})

    def test_publish_rejects_invalid_channel(self):
        with self.assertRaises(RedisValidationError):
            self.pubsub.publish("bad:channel", {})

    def test_subscribe_with_injected_source(self):
        source = [raw_message(id="1"), raw_message(id="2", type="ping")]
        subscription = self.pubsub.subscribe("orders", source=source)
        messages = list(subscription)
        self.assertEqual([m.id for m in messages], ["1"])
        self.assertEqual(subscription.channel, "events")
        self.assertEqual(subscription.raw_channel, "ff:events:orders")

    def test_subscribe_uses_client_subscribe(self):
        def source():
            return [raw_message()]

        self.redis.subscribe = lambda *channels: source()  # type: ignore[assignment]
        message = next(self.pubsub.subscribe("orders"))
        self.assertEqual(message.id, "m-1")

    def test_subscribe_uses_listen_when_available(self):
        fake = SimpleNamespace(listen=lambda: iter([raw_message()]))
        self.redis.subscribe = lambda *channels: fake  # type: ignore[assignment]
        self.assertEqual(next(self.pubsub.subscribe("orders")).id, "m-1")

    def test_psubscribe_builds_raw_arguments(self):
        subscription = self.pubsub.psubscribe(["ff:events:*", "other:*"], source=[])
        self.assertEqual(subscription.raw_channel, None)
        self.redis.psubscribe = lambda *patterns: iter([  # type: ignore[assignment]
            raw_message(pattern=patterns[0])
        ])
        message = next(self.pubsub.psubscribe(["x:*"]))
        self.assertEqual(message.pattern, "x:*")

    def test_psubscribe_passes_multiple_patterns(self):
        seen = []

        def fake_psubscribe(*patterns):
            seen.extend(patterns)
            return iter([])

        self.redis.psubscribe = fake_psubscribe  # type: ignore[assignment]
        list(self.pubsub.psubscribe(["a:*", "b:*"]))
        self.assertEqual(seen, ["a:*", "b:*"])

    def test_pubsub_constructor_validation(self):
        with self.assertRaises(RedisValidationError):
            RedisPubSub(None)  # type: ignore[arg-type]
        with self.assertRaises(RedisValidationError):
            RedisPubSub(self.redis, namespace="bad namespace")
        with self.assertRaises(RedisValidationError):
            RedisPubSub(self.redis, domain="bad:domain")


if __name__ == "__main__":
    unittest.main()

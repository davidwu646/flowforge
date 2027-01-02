"""Tests for time-windowed silences and matching suppression."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from flowforge.alerts import (
    Alert,
    AlertSilenceError,
    LabelMatcher,
    Silence,
    SilenceExistsError,
    SilenceManager,
    SilenceNotFoundError,
    SilenceStatus,
    Silences,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, current: datetime = T0) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


def make_alert(**labels: str) -> Alert:
    return Alert(labels=labels or {"service": "api"}, starts_at=T0)


class SilenceModelTests(unittest.TestCase):
    def test_direct_silence_construction_and_generated_id(self) -> None:
        silence = Silence([("service", "api")], T0, T0 + timedelta(hours=1))
        self.assertTrue(silence.id.startswith("silence-"))
        self.assertEqual(silence.matchers[0], LabelMatcher("service", "api"))

    def test_direct_silence_with_explicit_id(self) -> None:
        silence = Silence(
            matchers=[LabelMatcher("service", "api")],
            starts_at=T0,
            ends_at=T0 + timedelta(minutes=10),
            id="maint-1",
            created_by="ops",
            comment="maintenance",
        )
        self.assertEqual(silence.id, "maint-1")
        self.assertEqual(silence.created_by, "ops")
        self.assertEqual(silence.comment, "maintenance")

    def test_silence_rejects_empty_matchers(self) -> None:
        with self.assertRaises(AlertSilenceError):
            Silence([], T0, T0 + timedelta(minutes=1))

    def test_silence_rejects_invalid_time_window(self) -> None:
        with self.assertRaises(AlertSilenceError):
            Silence([("service", "api")], T0, T0)
        with self.assertRaises(AlertSilenceError):
            Silence([("service", "api")], T0, T0 - timedelta(seconds=1))

    def test_silence_rejects_invalid_id_creator_and_comment(self) -> None:
        with self.assertRaises(AlertSilenceError):
            Silence([("service", "api")], T0, T0 + timedelta(minutes=1), id="")
        with self.assertRaises(AlertSilenceError):
            Silence([("service", "api")], T0, T0 + timedelta(minutes=1), created_by="bad\nname")
        with self.assertRaises(AlertSilenceError):
            Silence([("service", "api")], T0, T0 + timedelta(minutes=1), comment="bad\x00comment")

    def test_silence_rejects_conflicting_ids(self) -> None:
        with self.assertRaises(AlertSilenceError):
            Silence([("service", "api")], T0, T0 + timedelta(minutes=1), id="a", silence_id="b")

    def test_silence_matches_exact_regex_and_negative(self) -> None:
        silence = Silence(
            [LabelMatcher("service", "api"), LabelMatcher("env", "=~", "prod|stage"), LabelMatcher("region", "!=", "eu")],
            T0,
            T0 + timedelta(hours=1),
        )
        self.assertTrue(silence.matches(make_alert(service="api", env="prod", region="us")))
        self.assertFalse(silence.matches(make_alert(service="api", env="dev", region="us")))
        self.assertFalse(silence.matches(make_alert(service="api", env="prod", region="eu")))

    def test_silence_matches_invalid_target(self) -> None:
        silence = Silence([("service", "api")], T0, T0 + timedelta(minutes=1))
        with self.assertRaises(AlertSilenceError):
            silence.matches(["service", "api"])  # type: ignore[arg-type]

    def test_silence_boundary_states(self) -> None:
        silence = Silence([("service", "api")], T0, T0 + timedelta(minutes=10))
        self.assertTrue(silence.is_pending(T0 - timedelta(seconds=1)))
        self.assertTrue(silence.is_active(T0))
        self.assertFalse(silence.is_active(T0 + timedelta(minutes=10)))
        self.assertTrue(silence.is_expired(T0 + timedelta(minutes=10)))
        self.assertEqual(silence.status_at(T0 - timedelta(seconds=1)), SilenceStatus.PENDING)
        self.assertEqual(silence.status_at(T0), SilenceStatus.ACTIVE)
        self.assertEqual(silence.status_at(T0 + timedelta(minutes=10)), SilenceStatus.EXPIRED)

    def test_silence_status_with_naive_timestamp(self) -> None:
        silence = Silence([("service", "api")], T0, T0 + timedelta(minutes=1))
        self.assertTrue(silence.is_active(datetime(2026, 1, 1, 12, 0)))

    def test_silence_serialization_roundtrip(self) -> None:
        silence = Silence(
            [("service", "=~", "api.*")],
            T0,
            T0 + timedelta(hours=2),
            id="s1",
            created_by="ops",
            comment="planned",
        )
        self.assertEqual(Silence.from_dict(silence.to_dict()), silence)

    def test_silence_from_dict_validation(self) -> None:
        with self.assertRaises(AlertSilenceError):
            Silence.from_dict({})
        with self.assertRaises(AlertSilenceError):
            Silence.from_dict("bad")  # type: ignore[arg-type]
        payload = {"matchers": {"service": "api"}, "starts_at": T0.isoformat(), "ends_at": (T0 + timedelta(minutes=1)).isoformat()}
        self.assertEqual(Silence.from_dict(payload).matchers, (LabelMatcher("service", "api"),))


class SilenceManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.manager = SilenceManager(clock=self.clock)

    def test_create_with_ends_at(self) -> None:
        silence = self.manager.create(
            [("service", "api")],
            starts_at=T0,
            ends_at=T0 + timedelta(hours=1),
            id="s1",
            created_by="ops",
            comment="maintenance",
        )
        self.assertEqual(silence.id, "s1")
        self.assertEqual(self.manager.get("s1"), silence)
        self.assertIn("s1", self.manager)

    def test_create_with_duration_and_ttl(self) -> None:
        first = self.manager.create([("service", "api")], duration=60, id="s1")
        second = self.manager.create([("service", "worker")], ttl=timedelta(minutes=2), id="s2")
        self.assertEqual(first.ends_at, T0 + timedelta(seconds=60))
        self.assertEqual(second.ends_at, T0 + timedelta(minutes=2))

    def test_create_uses_clock_when_now_omitted(self) -> None:
        self.clock.current = T0 + timedelta(hours=1)
        silence = self.manager.create([("service", "api")], duration=30, id="s1")
        self.assertEqual(silence.starts_at, T0 + timedelta(hours=1))
        self.assertEqual(silence.ends_at, T0 + timedelta(hours=1, seconds=30))

    def test_create_with_explicit_now(self) -> None:
        silence = self.manager.create([("service", "api")], duration=30, id="s1", now=T0 + timedelta(minutes=5))
        self.assertEqual(silence.starts_at, T0 + timedelta(minutes=5))

    def test_create_requires_end_or_duration(self) -> None:
        with self.assertRaises(AlertSilenceError):
            self.manager.create([("service", "api")])

    def test_create_rejects_conflicting_duration_options(self) -> None:
        with self.assertRaises(AlertSilenceError):
            self.manager.create([("service", "api")], duration=10, ttl=20)
        with self.assertRaises(AlertSilenceError):
            self.manager.create(
                [("service", "api")],
                starts_at=T0,
                ends_at=T0 + timedelta(minutes=1),
                duration=10,
            )

    def test_add_prebuilt_silence_and_duplicate_id(self) -> None:
        silence = Silence([("service", "api")], T0, T0 + timedelta(minutes=1), id="s1")
        self.assertEqual(self.manager.add(silence), silence)
        with self.assertRaises(SilenceExistsError):
            self.manager.add(silence)

    def test_add_rejects_non_silence(self) -> None:
        with self.assertRaises(AlertSilenceError):
            self.manager.add("bad")  # type: ignore[arg-type]

    def test_get_unknown_silence_raises(self) -> None:
        with self.assertRaises(SilenceNotFoundError):
            self.manager.get("missing")

    def test_find_and_delete(self) -> None:
        self.manager.create([("service", "api")], duration=60, id="s1")
        self.assertEqual(self.manager.find("s1").id, "s1")  # type: ignore[union-attr]
        self.assertTrue(self.manager.delete("s1"))
        self.assertFalse(self.manager.delete("s1"))
        self.assertIsNone(self.manager.find("s1"))

    def test_remove_alias(self) -> None:
        self.manager.create([("service", "api")], duration=60, id="s1")
        self.assertTrue(self.manager.remove("s1"))

    def test_active_and_matching_exclude_pending_and_expired(self) -> None:
        self.manager.create([("service", "api")], starts_at=T0 + timedelta(minutes=10), duration=60, id="future")
        self.manager.create([("service", "api")], starts_at=T0 - timedelta(minutes=10), ends_at=T0 - timedelta(minutes=1), id="past")
        self.manager.create([("service", "api")], starts_at=T0, duration=60, id="active")
        self.assertEqual([item.id for item in self.manager.active()], ["active"])
        self.assertEqual([item.id for item in self.manager.matching(make_alert(service="api"))], ["active"])

    def test_matching_returns_all_matching_active_silences(self) -> None:
        self.manager.create([("service", "api")], duration=60, id="s2")
        self.manager.create([("service", "=~", "api.*")], duration=120, id="s1")
        self.manager.create([("service", "worker")], duration=60, id="s3")
        matches = self.manager.matching({"service": "api"})
        self.assertEqual([item.id for item in matches], ["s1", "s2"])

    def test_is_silenced_and_suppresses(self) -> None:
        self.manager.create([("service", "api")], duration=60, id="s1")
        alert = make_alert(service="api")
        self.assertTrue(self.manager.is_silenced(alert))
        self.assertTrue(self.manager.suppresses(alert))
        self.assertFalse(self.manager.is_silenced(make_alert(service="worker")))
        self.assertFalse(self.manager.is_silenced(alert, now=T0 + timedelta(seconds=60)))

    def test_expire_removes_and_returns_expired_silences(self) -> None:
        self.manager.create([("service", "api")], duration=10, id="due")
        self.manager.create([("service", "worker")], duration=60, id="later")
        expired = self.manager.expire(now=T0 + timedelta(seconds=10))
        self.assertEqual([item.id for item in expired], ["due"])
        self.assertFalse(self.manager.find("due"))
        self.assertIsNotNone(self.manager.find("later"))

    def test_expire_due_alias(self) -> None:
        self.manager.create([("service", "api")], duration=10, id="due")
        self.assertEqual(len(self.manager.expire_due(now=T0 + timedelta(seconds=10))), 1)

    def test_list_filters(self) -> None:
        self.manager.create([("service", "api")], starts_at=T0 + timedelta(minutes=10), duration=60, id="future")
        self.manager.create([("service", "api")], starts_at=T0 - timedelta(minutes=10), ends_at=T0 - timedelta(minutes=1), id="past")
        self.manager.create([("service", "api")], starts_at=T0, duration=60, id="active")
        self.assertEqual({item.id for item in self.manager.list()}, {"active", "future"})
        self.assertEqual({item.id for item in self.manager.list(include_expired=True)}, {"active", "future", "past"})
        self.assertEqual({item.id for item in self.manager.list(include_pending=False)}, {"active"})
        self.assertEqual({item.id for item in self.manager.list(include_pending=False, include_expired=True)}, {"active", "past"})
        self.assertEqual({item.id for item in self.manager.list(active_only=True)}, {"active"})

    def test_clear_len_and_alias(self) -> None:
        self.assertIs(Silences, SilenceManager)
        self.manager.create([("service", "api")], duration=60, id="s1")
        self.manager.create([("service", "api")], duration=60, id="s2")
        self.assertEqual(len(self.manager), 2)
        self.assertEqual(self.manager.clear(), 2)
        self.assertEqual(len(self.manager), 0)

    def test_create_with_custom_silence_id_and_conflict(self) -> None:
        silence = self.manager.create([("service", "api")], duration=60, silence_id="custom")
        self.assertEqual(silence.id, "custom")
        with self.assertRaises(AlertSilenceError):
            self.manager.create([("service", "api")], duration=60, id="a", silence_id="b")

    def test_negative_duration_is_rejected(self) -> None:
        with self.assertRaises(AlertSilenceError):
            self.manager.create([("service", "api")], duration=-1)


if __name__ == "__main__":
    unittest.main()

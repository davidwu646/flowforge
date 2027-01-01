"""Standard-library tests for session lifecycle, expiry, limits, and binding."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone

from flowforge.identity.errors import (
    IdentityValidationError,
    SessionExpiredError,
    SessionFingerprintMismatchError,
    SessionLimitError,
    SessionNotFoundError,
    SessionRevokedError,
    StateImportError,
)
from flowforge.identity.models import FingerprintPolicy, Session
from flowforge.identity.sessions import FingerprintCheck, SessionManager

UTC = timezone.utc
T0 = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now = self.now + timedelta(**kwargs)


def sequence_factory(*values: str):
    iterator = iter(values)
    return lambda: next(iterator)


class SessionCreationTests(unittest.TestCase):
    def test_create_session_uses_injected_id_and_clock(self) -> None:
        clock = Clock()
        manager = SessionManager(
            clock=clock,
            token_factory=lambda: "session-1",
            session_ttl=timedelta(minutes=10),
            absolute_ttl=timedelta(hours=1),
        )
        session = manager.create_session("user-1", ip="203.0.113.5", user_agent="agent")
        self.assertEqual(session.id, "session-1")
        self.assertEqual(session.user_id, "user-1")
        self.assertEqual(session.created_at, T0)
        self.assertEqual(session.last_seen_at, T0)
        self.assertEqual(session.expires_at, T0 + timedelta(minutes=10))
        self.assertEqual(session.absolute_expires_at, T0 + timedelta(hours=1))
        self.assertEqual(session.ip, "203.0.113.5")
        self.assertFalse(session.revoked)

    def test_default_ids_are_random_and_long(self) -> None:
        manager = SessionManager(clock=Clock())
        first = manager.create_session("user-1")
        second = manager.create_session("user-1")
        self.assertGreaterEqual(len(first.id), 32)
        self.assertNotEqual(first.id, second.id)

    def test_create_session_validates_configuration(self) -> None:
        invalid = (
            {"clock": 123},
            {"token_factory": 123},
            {"session_ttl": timedelta(0)},
            {"absolute_ttl": timedelta(0)},
            {"session_ttl": timedelta(hours=2), "absolute_ttl": timedelta(hours=1)},
            {"max_sessions_per_user": -1},
            {"max_sessions_per_user": True},
            {"evict_oldest": "yes"},
            {"fingerprint_policy": "bogus"},
        )
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(IdentityValidationError):
                    SessionManager(**kwargs)  # type: ignore[arg-type]

    def test_create_session_rejects_id_collision(self) -> None:
        manager = SessionManager(clock=Clock(), token_factory=lambda: "same")
        manager.create_session("user-1")
        with self.assertRaises(Exception) as ctx:
            manager.create_session("user-1")
        self.assertEqual(ctx.exception.code, "SESSION_ERROR")

    def test_session_limit_zero_is_unlimited(self) -> None:
        manager = SessionManager(
            clock=Clock(),
            max_sessions_per_user=0,
            evict_oldest=False,
        )
        for index in range(25):
            manager.create_session("user-1")
        self.assertEqual(manager.count_active("user-1"), 25)


class SessionTouchAndExpiryTests(unittest.TestCase):
    def test_session_is_active_until_expiry_boundary(self) -> None:
        clock = Clock()
        manager = SessionManager(clock=clock, session_ttl=timedelta(minutes=10))
        session = manager.create_session("user-1")
        self.assertTrue(manager.is_active(session.id))
        clock.advance(minutes=9, seconds=59)
        self.assertTrue(manager.is_active(session.id))
        clock.advance(seconds=1)
        self.assertFalse(manager.is_active(session.id))

    def test_touch_refreshes_sliding_expiry(self) -> None:
        clock = Clock()
        manager = SessionManager(
            clock=clock,
            token_factory=lambda: "s1",
            session_ttl=timedelta(minutes=10),
            absolute_ttl=timedelta(hours=1),
        )
        session = manager.create_session("user-1")
        clock.advance(minutes=5)
        touched = manager.touch(session.id)
        self.assertEqual(touched.expires_at, T0 + timedelta(minutes=15))
        self.assertEqual(touched.last_seen_at, T0 + timedelta(minutes=5))
        self.assertEqual(touched.created_at, T0)

    def test_touch_expired_session_raises_at_boundary(self) -> None:
        clock = Clock()
        manager = SessionManager(clock=clock, session_ttl=timedelta(minutes=10))
        session = manager.create_session("user-1")
        clock.advance(minutes=10)
        with self.assertRaises(SessionExpiredError) as ctx:
            manager.touch(session.id)
        self.assertEqual(ctx.exception.reason, "idle_timeout")
        self.assertEqual(ctx.exception.session_id, session.id)
        self.assertEqual(ctx.exception.expired_at, session.expires_at)

    def test_touch_unknown_session_raises(self) -> None:
        manager = SessionManager(clock=Clock())
        with self.assertRaises(SessionNotFoundError) as ctx:
            manager.touch("missing")
        self.assertEqual(ctx.exception.session_id, "missing")
        self.assertEqual(ctx.exception.token_type, "session")

    def test_touch_revoked_session_raises(self) -> None:
        manager = SessionManager(clock=Clock(), token_factory=lambda: "s1")
        session = manager.create_session("user-1")
        manager.revoke(session.id)
        with self.assertRaises(SessionRevokedError) as ctx:
            manager.touch(session.id)
        self.assertEqual(ctx.exception.session_id, "s1")

    def test_touch_respects_absolute_lifetime_cap(self) -> None:
        clock = Clock()
        manager = SessionManager(
            clock=clock,
            token_factory=lambda: "s1",
            session_ttl=timedelta(minutes=10),
            absolute_ttl=timedelta(minutes=25),
        )
        session = manager.create_session("user-1")
        clock.advance(minutes=5)
        self.assertEqual(manager.touch(session.id).expires_at, T0 + timedelta(minutes=15))
        clock.advance(minutes=5)
        self.assertEqual(manager.touch(session.id).expires_at, T0 + timedelta(minutes=20))
        clock.advance(minutes=5)
        self.assertEqual(manager.touch(session.id).expires_at, T0 + timedelta(minutes=25))
        clock.advance(minutes=9)
        self.assertEqual(manager.touch(session.id).expires_at, T0 + timedelta(minutes=25))
        clock.advance(minutes=1)
        with self.assertRaises(SessionExpiredError) as ctx:
            manager.touch(session.id)
        self.assertEqual(ctx.exception.reason, "absolute_expiry")
        self.assertEqual(ctx.exception.expired_at, T0 + timedelta(minutes=25))

    def test_absolute_cap_boundary_is_inactive(self) -> None:
        clock = Clock()
        manager = SessionManager(
            clock=clock,
            session_ttl=timedelta(minutes=20),
            absolute_ttl=timedelta(minutes=20),
        )
        session = manager.create_session("user-1")
        clock.advance(minutes=19, seconds=59)
        self.assertTrue(manager.is_active(session.id))
        clock.advance(seconds=1)
        self.assertFalse(manager.is_active(session.id))

    def test_refresh_alias_updates_last_seen(self) -> None:
        clock = Clock()
        manager = SessionManager(clock=clock, token_factory=lambda: "s1")
        session = manager.create_session("user-1")
        clock.advance(minutes=2)
        refreshed = manager.refresh(session.id)
        self.assertEqual(refreshed.last_seen_at, T0 + timedelta(minutes=2))


class SessionRevocationAndListingTests(unittest.TestCase):
    def test_revoke_is_idempotent_and_marks_inactive(self) -> None:
        manager = SessionManager(clock=Clock(), token_factory=lambda: "s1")
        session = manager.create_session("user-1")
        revoked = manager.revoke(session.id)
        self.assertTrue(revoked.revoked)
        self.assertFalse(manager.is_active(session.id))
        self.assertEqual(manager.revoke(session.id), revoked)
        self.assertEqual(manager.list_active_sessions("user-1"), [])

    def test_revoke_unknown_session_raises(self) -> None:
        manager = SessionManager(clock=Clock())
        with self.assertRaises(SessionNotFoundError):
            manager.revoke("missing")

    def test_revoke_all_for_user_with_exception(self) -> None:
        manager = SessionManager(
            clock=Clock(),
            token_factory=sequence_factory("s1", "s2", "s3", "s4"),
        )
        for _ in range(3):
            manager.create_session("user-1")
        other = manager.create_session("user-2")
        self.assertEqual(manager.revoke_all_for_user("user-1", except_session_id="s2"), 2)
        self.assertFalse(manager.is_active("s1"))
        self.assertTrue(manager.is_active("s2"))
        self.assertFalse(manager.is_active("s3"))
        self.assertTrue(manager.is_active(other.id))
        self.assertEqual(manager.revoke_all_for_user("user-1"), 1)
        self.assertFalse(manager.is_active("s2"))

    def test_revoke_all_ignores_already_revoked(self) -> None:
        manager = SessionManager(clock=Clock(), token_factory=sequence_factory("s1", "s2"))
        manager.create_session("user-1")
        manager.create_session("user-1")
        manager.revoke("s1")
        self.assertEqual(manager.revoke_all_for_user("user-1"), 1)

    def test_list_active_sessions_sorted_and_filtered(self) -> None:
        clock = Clock()
        manager = SessionManager(
            clock=clock,
            token_factory=sequence_factory("s2", "s1", "s3"),
            session_ttl=timedelta(minutes=10),
        )
        manager.create_session("user-1")
        manager.create_session("user-1")
        clock.advance(seconds=1)
        manager.create_session("user-2")
        self.assertEqual([s.id for s in manager.list_active_sessions("user-1")], ["s1", "s2"])
        self.assertEqual([s.id for s in manager.list_active_sessions("user-2")], ["s3"])
        self.assertEqual(manager.count_active("user-1"), 2)

    def test_list_active_excludes_expired_and_revoked(self) -> None:
        clock = Clock()
        manager = SessionManager(
            clock=clock,
            token_factory=sequence_factory("s1", "s2", "s3"),
            session_ttl=timedelta(minutes=10),
        )
        manager.create_session("user-1")
        manager.create_session("user-1")
        manager.revoke("s2")
        clock.advance(minutes=10)
        manager.create_session("user-1")
        self.assertEqual([s.id for s in manager.list_active_sessions("user-1")], ["s3"])

    def test_prune_expired_removes_inactive_sessions(self) -> None:
        clock = Clock()
        manager = SessionManager(
            clock=clock,
            token_factory=sequence_factory("s1", "s2", "s3"),
            session_ttl=timedelta(minutes=10),
        )
        manager.create_session("user-1")
        manager.create_session("user-1")
        manager.revoke("s2")
        clock.advance(minutes=5)
        manager.create_session("user-1")
        clock.advance(minutes=6)
        removed = manager.prune_expired()
        self.assertEqual([s.id for s in removed], ["s1", "s2"])
        self.assertEqual([s.id for s in manager.list_sessions()], ["s3"])

    def test_prune_expired_empty(self) -> None:
        manager = SessionManager(clock=Clock(), token_factory=lambda: "s1")
        manager.create_session("user-1")
        self.assertEqual(manager.prune_expired(), [])

    def test_get_and_list_sessions(self) -> None:
        manager = SessionManager(clock=Clock(), token_factory=sequence_factory("s1", "s2"))
        first = manager.create_session("user-1")
        second = manager.create_session("user-2")
        self.assertEqual(manager.get("s1"), first)
        self.assertIsNone(manager.get("missing"))
        self.assertEqual(manager.list_sessions(), [first, second])
        self.assertEqual(manager.list_sessions("user-2"), [second])


class SessionLimitAndEvictionTests(unittest.TestCase):
    def test_limit_rejects_when_eviction_disabled(self) -> None:
        manager = SessionManager(
            clock=Clock(),
            token_factory=sequence_factory("s1", "s2", "s3"),
            max_sessions_per_user=2,
            evict_oldest=False,
        )
        manager.create_session("user-1")
        manager.create_session("user-1")
        with self.assertRaises(SessionLimitError) as ctx:
            manager.create_session("user-1")
        self.assertEqual(ctx.exception.user_id, "user-1")
        self.assertEqual(ctx.exception.limit, 2)
        self.assertEqual(ctx.exception.active_count, 2)
        self.assertEqual(len(manager.list_active_sessions("user-1")), 2)

    def test_eviction_revokes_oldest_first(self) -> None:
        clock = Clock()
        manager = SessionManager(
            clock=clock,
            token_factory=sequence_factory("s1", "s2", "s3", "s4"),
            max_sessions_per_user=2,
            evict_oldest=True,
        )
        manager.create_session("user-1")
        manager.create_session("user-1")
        clock.advance(seconds=1)
        manager.create_session("user-1")
        self.assertFalse(manager.is_active("s1"))
        self.assertTrue(manager.is_active("s2"))
        self.assertTrue(manager.is_active("s3"))
        clock.advance(seconds=1)
        manager.create_session("user-1")
        self.assertFalse(manager.is_active("s2"))
        self.assertEqual([s.id for s in manager.list_active_sessions("user-1")], ["s3", "s4"])

    def test_eviction_ignores_expired_sessions(self) -> None:
        clock = Clock()
        manager = SessionManager(
            clock=clock,
            token_factory=sequence_factory("s1", "s2"),
            session_ttl=timedelta(minutes=10),
            max_sessions_per_user=1,
            evict_oldest=True,
        )
        manager.create_session("user-1")
        clock.advance(minutes=11)
        manager.create_session("user-1")
        stored = manager.get("s1")
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertFalse(stored.revoked)
        self.assertEqual([s.id for s in manager.list_active_sessions("user-1")], ["s2"])


class SessionFingerprintTests(unittest.TestCase):
    def make_session(self, policy: FingerprintPolicy | str) -> tuple[SessionManager, Session]:
        manager = SessionManager(
            clock=Clock(),
            token_factory=lambda: "s1",
            fingerprint_policy=policy,
        )
        session = manager.create_session("user-1", ip="203.0.113.5", user_agent="agent-1")
        return manager, session

    def test_allow_policy_reports_mismatch_without_raising(self) -> None:
        manager, session = self.make_session(FingerprintPolicy.ALLOW)
        check = manager.check_fingerprint(session, ip="198.51.100.9", user_agent="agent-2")
        self.assertIsInstance(check, FingerprintCheck)
        self.assertEqual(check.mismatches, ("ip", "user_agent"))
        self.assertEqual(check.action, FingerprintPolicy.ALLOW)
        self.assertFalse(check.matched)
        self.assertFalse(check.rejected)
        self.assertEqual(manager.touch(session.id, ip="198.51.100.9").id, "s1")

    def test_warn_policy_reports_without_raising(self) -> None:
        manager, session = self.make_session(FingerprintPolicy.WARN)
        check = manager.check_fingerprint(session, ip="198.51.100.9")
        self.assertEqual(check.mismatches, ("ip",))
        self.assertFalse(check.rejected)
        self.assertTrue(manager.touch(session.id, ip="198.51.100.9").id)

    def test_reject_policy_raises_and_keeps_session_unchanged(self) -> None:
        manager, session = self.make_session(FingerprintPolicy.REJECT)
        with self.assertRaises(SessionFingerprintMismatchError) as ctx:
            manager.check_fingerprint(session, ip="198.51.100.9", user_agent="other")
        self.assertEqual(ctx.exception.mismatches, ("ip", "user_agent"))
        self.assertEqual(ctx.exception.policy, "reject")
        with self.assertRaises(SessionFingerprintMismatchError):
            manager.touch(session.id, ip="198.51.100.9")
        self.assertEqual(manager.get("s1"), session)

    def test_matching_and_missing_fingerprint_values(self) -> None:
        manager, session = self.make_session(FingerprintPolicy.REJECT)
        self.assertTrue(
            manager.check_fingerprint(
                session,
                ip="203.0.113.5",
                user_agent="agent-1",
            ).matched
        )
        self.assertTrue(manager.check_fingerprint(session).matched)
        self.assertTrue(manager.check_fingerprint(session, ip=None, user_agent=None).matched)
        self.assertEqual(manager.touch(session.id).id, "s1")

    def test_unbound_session_never_mismatches(self) -> None:
        manager = SessionManager(clock=Clock(), fingerprint_policy=FingerprintPolicy.REJECT)
        session = manager.create_session("user-1")
        self.assertTrue(
            manager.check_fingerprint(session, ip="1.1.1.1", user_agent="ua").matched
        )

    def test_single_field_mismatch_reporting(self) -> None:
        manager, session = self.make_session(FingerprintPolicy.WARN)
        ip_only = manager.check_fingerprint(session, ip="198.51.100.9", user_agent="agent-1")
        self.assertEqual(ip_only.mismatches, ("ip",))
        ua_only = manager.check_fingerprint(session, ip="203.0.113.5", user_agent="other")
        self.assertEqual(ua_only.mismatches, ("user_agent",))


class SessionStateTests(unittest.TestCase):
    def test_export_import_round_trip(self) -> None:
        clock = Clock()
        manager = SessionManager(
            clock=clock,
            token_factory=sequence_factory("s1", "s2"),
            session_ttl=timedelta(minutes=10),
        )
        manager.create_session("user-1", ip="203.0.113.5", user_agent="agent")
        clock.advance(seconds=5)
        manager.create_session("user-2")
        exported = manager.export_state()
        restored = SessionManager(clock=clock)
        restored.import_state(json.loads(json.dumps(exported)))
        self.assertEqual(restored.export_state(), exported)
        self.assertEqual(restored.list_sessions(), manager.list_sessions())

    def test_import_state_rejects_corruption_atomically(self) -> None:
        manager = SessionManager(clock=Clock(), token_factory=lambda: "s1")
        manager.create_session("user-1")
        before = manager.export_state()
        corruptions = (
            {"sessions": "not-a-list"},
            {"sessions": [{"id": "s2"}]},
            {"sessions": [manager.get("s1").to_dict(), manager.get("s1").to_dict()]},
            {},
        )
        for state in corruptions:
            with self.subTest(state=state):
                with self.assertRaises(StateImportError):
                    manager.import_state(state)
                self.assertEqual(manager.export_state(), before)

    def test_replace_all_rejects_duplicates_and_non_sessions(self) -> None:
        manager = SessionManager(clock=Clock(), token_factory=lambda: "s1")
        session = manager.create_session("user-1")
        with self.assertRaises(StateImportError):
            manager.replace_all([session, session])
        with self.assertRaises(StateImportError):
            manager.replace_all([session, "not-a-session"])  # type: ignore[list-item]


if __name__ == "__main__":
    unittest.main()

"""Standard-library tests for invitations, token rotation, and expiry sweeps."""

from __future__ import annotations

import hashlib
import json
import unittest
from datetime import datetime, timedelta, timezone

from flowforge.identity.errors import (
    IdentityValidationError,
    InvalidEmailError,
    InvalidTokenError,
    InvitationAlreadyAcceptedError,
    InvitationEmailMismatchError,
    InvitationError,
    InvitationExpiredError,
    InvitationNotFoundError,
    InvitationResendCooldownError,
    InvitationResendLimitError,
    InvitationRevokedError,
    StateImportError,
)
from flowforge.identity.invitations import InvitationService, hash_invitation_token
from flowforge.identity.models import Invitation, InvitationStatus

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


class InvitationCreationTests(unittest.TestCase):
    def test_create_stores_hash_only_and_returns_raw_token_once(self) -> None:
        clock = Clock()
        service = InvitationService(
            clock=clock,
            token_factory=lambda: "raw-token-value-1234567890",
            id_factory=lambda: "inv-1",
        )
        issued = service.create_invitation(
            " Bob@Example.COM ",
            "tenant-1",
            "editor",
            "alice",
        )
        expected_hash = hashlib.sha256(b"raw-token-value-1234567890").hexdigest()
        self.assertEqual(issued.token, "raw-token-value-1234567890")
        self.assertEqual(issued.invitation.id, "inv-1")
        self.assertEqual(issued.invitation.email, "bob@example.com")
        self.assertEqual(issued.invitation.tenant_id, "tenant-1")
        self.assertEqual(issued.invitation.role, "editor")
        self.assertEqual(issued.invitation.invited_by, "alice")
        self.assertEqual(issued.invitation.token_hash, expected_hash)
        self.assertEqual(issued.invitation.status, InvitationStatus.PENDING)
        self.assertEqual(issued.invitation.created_at, T0)
        self.assertEqual(issued.invitation.expires_at, T0 + timedelta(days=7))
        self.assertEqual(issued.invitation.resend_count, 0)
        self.assertNotIn(issued.token, repr(issued))
        self.assertNotIn(issued.token, json.dumps(issued.invitation.to_dict()))

    def test_create_custom_ttl_and_default_ids_and_tokens(self) -> None:
        clock = Clock()
        service = InvitationService(clock=clock)
        first = service.create_invitation("a@example.com", "t1", "viewer", "admin", ttl=timedelta(hours=1))
        second = service.create_invitation("b@example.com", "t1", "viewer", "admin")
        self.assertTrue(first.invitation.id.startswith("inv_"))
        self.assertNotEqual(first.invitation.id, second.invitation.id)
        self.assertEqual(first.invitation.expires_at, T0 + timedelta(hours=1))
        self.assertGreaterEqual(len(first.token), 32)
        self.assertNotEqual(first.token, second.token)

    def test_create_validates_inputs_and_configuration(self) -> None:
        service = InvitationService(clock=Clock())
        with self.assertRaises(InvalidEmailError):
            service.create_invitation("bad", "t1", "viewer", "admin")
        for args in (("", "t1", "viewer", "admin"), ("a@example.com", "", "viewer", "admin"), ("a@example.com", "t1", "", "admin"), ("a@example.com", "t1", "viewer", "")):
            with self.subTest(args=args):
                with self.assertRaises(IdentityValidationError):
                    service.create_invitation(*args)
        for ttl in (timedelta(0), timedelta(seconds=-1)):
            with self.assertRaises(IdentityValidationError):
                service.create_invitation("a@example.com", "t1", "viewer", "admin", ttl=ttl)
        for kwargs in (
            {"clock": 1},
            {"token_factory": 1},
            {"id_factory": 1},
            {"invitation_ttl": timedelta(0)},
            {"max_resends": -1},
            {"max_resends": True},
            {"resend_cooldown": timedelta(seconds=-1)},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(IdentityValidationError):
                    InvitationService(**kwargs)  # type: ignore[arg-type]

    def test_hash_invitation_token_is_sha256_and_validates(self) -> None:
        self.assertEqual(hash_invitation_token("abc"), hashlib.sha256(b"abc").hexdigest())
        for value in ("", None, 123, "a\nb"):
            with self.subTest(value=value):
                with self.assertRaises(IdentityValidationError):
                    hash_invitation_token(value)  # type: ignore[arg-type]


class InvitationAcceptanceTests(unittest.TestCase):
    def make_issued(self, **kwargs: object):
        clock = Clock()
        service = InvitationService(
            clock=clock,
            token_factory=lambda: "token-1",
            id_factory=lambda: "inv-1",
            **kwargs,  # type: ignore[arg-type]
        )
        issued = service.create_invitation("bob@example.com", "tenant-1", "editor", "alice")
        return clock, service, issued

    def test_accept_marks_accepted_and_is_single_use(self) -> None:
        _, service, issued = self.make_issued()
        accepted = service.accept(issued.token, email="BOB@Example.COM")
        self.assertEqual(accepted.status, InvitationStatus.ACCEPTED)
        self.assertEqual(accepted.accepted_at, T0)
        with self.assertRaises(InvitationAlreadyAcceptedError) as ctx:
            service.accept(issued.token, email="bob@example.com")
        self.assertEqual(ctx.exception.invitation_id, "inv-1")
        self.assertEqual(ctx.exception.accepted_at, T0)

    def test_accept_unknown_token_raises_not_found(self) -> None:
        _, service, _ = self.make_issued()
        with self.assertRaises(InvitationNotFoundError) as ctx:
            service.accept("unknown-token")
        self.assertIsInstance(ctx.exception, InvitationError)
        self.assertIsInstance(ctx.exception, InvalidTokenError)
        self.assertEqual(ctx.exception.reason, "unknown_token")
        with self.assertRaises(IdentityValidationError):
            service.accept("")

    def test_accept_enforces_email_match(self) -> None:
        _, service, issued = self.make_issued()
        with self.assertRaises(InvitationEmailMismatchError) as ctx:
            service.accept(issued.token, email="mallory@example.com")
        self.assertEqual(ctx.exception.provided_email, "mallory@example.com")
        self.assertEqual(ctx.exception.expected_email, "bob@example.com")
        with self.assertRaises(InvalidEmailError):
            service.accept(issued.token, email="not-an-email")
        accepted = service.accept(issued.token, email="bob@example.com")
        self.assertEqual(accepted.status, InvitationStatus.ACCEPTED)

    def test_accept_without_email_succeeds(self) -> None:
        _, service, issued = self.make_issued()
        accepted = service.accept(issued.token)
        self.assertEqual(accepted.status, InvitationStatus.ACCEPTED)

    def test_accept_expired_marks_expired(self) -> None:
        clock, service, issued = self.make_issued()
        clock.advance(days=7)
        with self.assertRaises(InvitationExpiredError) as ctx:
            service.accept(issued.token)
        self.assertEqual(ctx.exception.invitation_id, "inv-1")
        self.assertEqual(ctx.exception.expired_at, T0 + timedelta(days=7))
        stored = service.get("inv-1")
        assert stored is not None
        self.assertEqual(stored.status, InvitationStatus.EXPIRED)
        with self.assertRaises(InvitationExpiredError):
            service.accept(issued.token)

    def test_accept_expiry_boundary(self) -> None:
        clock, service, issued = self.make_issued()
        clock.advance(days=7, seconds=-1)
        accepted = service.accept(issued.token)
        self.assertEqual(accepted.status, InvitationStatus.ACCEPTED)
        clock2, service2, issued2 = self.make_issued()
        clock2.advance(days=7)
        with self.assertRaises(InvitationExpiredError):
            service2.accept(issued2.token)

    def test_accept_revoked_raises(self) -> None:
        _, service, issued = self.make_issued()
        service.revoke("inv-1")
        with self.assertRaises(InvitationRevokedError) as ctx:
            service.accept(issued.token)
        self.assertEqual(ctx.exception.invitation_id, "inv-1")


class InvitationRevokeAndResendTests(unittest.TestCase):
    def make_service(self, **kwargs: object):
        clock = Clock()
        defaults: dict[str, object] = {
            "clock": clock,
            "token_factory": sequence_factory("tok-1", "tok-2", "tok-3", "tok-4"),
            "id_factory": sequence_factory("inv-1", "inv-2", "inv-3", "inv-4"),
            "resend_cooldown": timedelta(0),
        }
        defaults.update(kwargs)
        return clock, InvitationService(**defaults)  # type: ignore[arg-type]

    def test_revoke_pending_is_idempotent(self) -> None:
        _, service = self.make_service()
        issued = service.create_invitation("bob@example.com", "t1", "editor", "alice")
        revoked = service.revoke(issued.invitation.id)
        self.assertEqual(revoked.status, InvitationStatus.REVOKED)
        self.assertEqual(service.revoke(issued.invitation.id), revoked)

    def test_revoke_unknown_raises(self) -> None:
        _, service = self.make_service()
        with self.assertRaises(InvitationNotFoundError) as ctx:
            service.revoke("missing")
        self.assertEqual(ctx.exception.invitation_id, "missing")

    def test_revoke_accepted_raises(self) -> None:
        _, service = self.make_service()
        issued = service.create_invitation("bob@example.com", "t1", "editor", "alice")
        service.accept(issued.token)
        with self.assertRaises(InvitationAlreadyAcceptedError):
            service.revoke(issued.invitation.id)

    def test_revoke_expired_raises_and_marks_expired(self) -> None:
        clock, service = self.make_service()
        issued = service.create_invitation("bob@example.com", "t1", "editor", "alice")
        clock.advance(days=8)
        with self.assertRaises(InvitationExpiredError):
            service.revoke(issued.invitation.id)
        stored = service.get(issued.invitation.id)
        assert stored is not None
        self.assertEqual(stored.status, InvitationStatus.EXPIRED)

    def test_resend_rotates_token_extends_expiry_and_invalidates_old(self) -> None:
        clock, service = self.make_service()
        issued = service.create_invitation("bob@example.com", "t1", "editor", "alice")
        clock.advance(hours=1)
        resent = service.resend(issued.invitation.id)
        self.assertNotEqual(resent.token, issued.token)
        self.assertNotEqual(resent.invitation.token_hash, issued.invitation.token_hash)
        self.assertEqual(resent.invitation.resend_count, 1)
        self.assertEqual(resent.invitation.last_resent_at, T0 + timedelta(hours=1))
        self.assertEqual(resent.invitation.expires_at, T0 + timedelta(hours=1) + timedelta(days=7))
        with self.assertRaises(InvitationNotFoundError):
            service.accept(issued.token)
        accepted = service.accept(resent.token, email="bob@example.com")
        self.assertEqual(accepted.status, InvitationStatus.ACCEPTED)

    def test_resend_keeps_later_existing_expiry(self) -> None:
        clock, service = self.make_service()
        issued = service.create_invitation("bob@example.com", "t1", "editor", "alice", ttl=timedelta(days=30))
        clock.advance(hours=1)
        resent = service.resend(issued.invitation.id)
        self.assertEqual(resent.invitation.expires_at, issued.invitation.expires_at)

    def test_resend_state_contains_only_new_hash(self) -> None:
        _, service = self.make_service()
        issued = service.create_invitation("bob@example.com", "t1", "editor", "alice")
        resent = service.resend(issued.invitation.id)
        state = json.dumps(service.export_state())
        self.assertIn(resent.invitation.token_hash, state)
        self.assertNotIn(issued.invitation.token_hash, state)
        self.assertNotIn(issued.token, state)
        self.assertNotIn(resent.token, state)

    def test_resend_cooldown(self) -> None:
        clock, service = self.make_service(resend_cooldown=timedelta(minutes=5))
        issued = service.create_invitation("bob@example.com", "t1", "editor", "alice")
        clock.advance(minutes=1)
        with self.assertRaises(InvitationResendCooldownError) as ctx:
            service.resend(issued.invitation.id)
        self.assertAlmostEqual(ctx.exception.retry_after_seconds, 240.0)
        clock.advance(minutes=4)
        self.assertEqual(service.resend(issued.invitation.id).invitation.resend_count, 1)

    def test_resend_max_limit(self) -> None:
        clock, service = self.make_service(max_resends=2)
        issued = service.create_invitation("bob@example.com", "t1", "editor", "alice")
        service.resend(issued.invitation.id)
        service.resend(issued.invitation.id)
        with self.assertRaises(InvitationResendLimitError) as ctx:
            service.resend(issued.invitation.id)
        self.assertEqual(ctx.exception.max_resends, 2)
        self.assertEqual(ctx.exception.resend_count, 2)

    def test_resend_expired_revoked_accepted_unknown(self) -> None:
        clock, service = self.make_service()
        expired = service.create_invitation("a@example.com", "t1", "viewer", "admin")
        revoked = service.create_invitation("b@example.com", "t1", "viewer", "admin")
        accepted = service.create_invitation("c@example.com", "t1", "viewer", "admin")
        service.revoke(revoked.invitation.id)
        service.accept(accepted.token)
        clock.advance(days=8)
        with self.assertRaises(InvitationExpiredError):
            service.resend(expired.invitation.id)
        with self.assertRaises(InvitationRevokedError):
            service.resend(revoked.invitation.id)
        with self.assertRaises(InvitationAlreadyAcceptedError):
            service.resend(accepted.invitation.id)
        with self.assertRaises(InvitationNotFoundError):
            service.resend("missing")

    def test_resend_token_collision_raises(self) -> None:
        _, service = self.make_service(token_factory=lambda: "constant-token")
        issued = service.create_invitation("bob@example.com", "t1", "editor", "alice")
        with self.assertRaises(InvitationError) as ctx:
            service.resend(issued.invitation.id)
        self.assertEqual(ctx.exception.details["reason"], "token_collision")


class InvitationQueryAndStateTests(unittest.TestCase):
    def make_service(self, **kwargs: object):
        clock = Clock()
        defaults: dict[str, object] = {
            "clock": clock,
            "token_factory": sequence_factory("tok-1", "tok-2", "tok-3", "tok-4", "tok-5", "tok-6"),
            "id_factory": sequence_factory("inv-1", "inv-2", "inv-3", "inv-4", "inv-5", "inv-6"),
            "resend_cooldown": timedelta(0),
        }
        defaults.update(kwargs)
        return clock, InvitationService(**defaults)  # type: ignore[arg-type]

    def test_list_pending_per_tenant_excludes_other_states_and_expired(self) -> None:
        clock, service = self.make_service()
        inv1 = service.create_invitation("a@example.com", "tenant-a", "viewer", "admin", ttl=timedelta(hours=1))
        inv2 = service.create_invitation("b@example.com", "tenant-a", "editor", "admin")
        inv3 = service.create_invitation("c@example.com", "tenant-b", "viewer", "admin")
        inv4 = service.create_invitation("d@example.com", "tenant-a", "viewer", "admin")
        service.revoke(inv4.invitation.id)
        clock.advance(hours=2)
        pending_a = service.list_pending("tenant-a")
        self.assertEqual([item.id for item in pending_a], [inv2.invitation.id])
        pending_b = service.list_pending("tenant-b")
        self.assertEqual([item.id for item in pending_b], [inv3.invitation.id])
        self.assertEqual(service.get(inv1.invitation.id).status, InvitationStatus.PENDING)  # type: ignore[union-attr]

    def test_list_pending_sorted_by_creation(self) -> None:
        clock, service = self.make_service()
        first = service.create_invitation("a@example.com", "t1", "viewer", "admin")
        clock.advance(seconds=1)
        second = service.create_invitation("b@example.com", "t1", "viewer", "admin")
        self.assertEqual([i.id for i in service.list_pending("t1")], [first.invitation.id, second.invitation.id])

    def test_list_invitations_filter(self) -> None:
        _, service = self.make_service()
        first = service.create_invitation("a@example.com", "t1", "viewer", "admin")
        second = service.create_invitation("b@example.com", "t2", "viewer", "admin")
        self.assertEqual(len(service.list_invitations()), 2)
        self.assertEqual([i.id for i in service.list_invitations("t1")], [first.invitation.id])
        self.assertEqual([i.id for i in service.list_invitations("t2")], [second.invitation.id])

    def test_sweep_expired_marks_only_pending_expired(self) -> None:
        clock, service = self.make_service()
        expired = service.create_invitation("a@example.com", "t1", "viewer", "admin", ttl=timedelta(hours=1))
        live = service.create_invitation("b@example.com", "t1", "viewer", "admin")
        accepted = service.create_invitation("c@example.com", "t1", "viewer", "admin", ttl=timedelta(hours=1))
        service.accept(accepted.token)
        revoked = service.create_invitation("d@example.com", "t1", "viewer", "admin")
        service.revoke(revoked.invitation.id)
        clock.advance(hours=2)
        swept = service.sweep_expired()
        self.assertEqual([i.id for i in swept], [expired.invitation.id])
        self.assertEqual(service.get(expired.invitation.id).status, InvitationStatus.EXPIRED)  # type: ignore[union-attr]
        self.assertEqual(service.get(live.invitation.id).status, InvitationStatus.PENDING)  # type: ignore[union-attr]
        self.assertEqual(service.get(accepted.invitation.id).status, InvitationStatus.ACCEPTED)  # type: ignore[union-attr]
        self.assertEqual(service.get(revoked.invitation.id).status, InvitationStatus.REVOKED)  # type: ignore[union-attr]

    def test_sweep_expired_empty(self) -> None:
        _, service = self.make_service()
        service.create_invitation("a@example.com", "t1", "viewer", "admin")
        self.assertEqual(service.sweep_expired(), [])

    def test_get_returns_none_or_invitation(self) -> None:
        _, service = self.make_service()
        issued = service.create_invitation("a@example.com", "t1", "viewer", "admin")
        self.assertEqual(service.get(issued.invitation.id), issued.invitation)
        self.assertIsNone(service.get("missing"))

    def test_export_import_round_trip_preserves_acceptance(self) -> None:
        _, service = self.make_service()
        issued = service.create_invitation("a@example.com", "t1", "viewer", "admin")
        exported = service.export_state()
        restored = InvitationService(clock=Clock())
        restored.import_state(json.loads(json.dumps(exported)))
        self.assertEqual(restored.export_state(), exported)
        accepted = restored.accept(issued.token, email="a@example.com")
        self.assertEqual(accepted.status, InvitationStatus.ACCEPTED)

    def test_import_state_rejects_corruption_atomically(self) -> None:
        _, service = self.make_service()
        issued = service.create_invitation("a@example.com", "t1", "viewer", "admin")
        before = service.export_state()
        item = issued.invitation.to_dict()
        corruptions = (
            {"invitations": "not-a-list"},
            {},
            {"invitations": [item, item]},
            {"invitations": [dict(item, token_hash="raw-token")]},
            {"invitations": [dict(item, status="accepted")]},
            {"invitations": [dict(item, status="bogus")]},
        )
        for state in corruptions:
            with self.subTest(state=state):
                with self.assertRaises(StateImportError):
                    service.import_state(state)
                self.assertEqual(service.export_state(), before)

    def test_replace_all_rejects_duplicates_and_non_invitations(self) -> None:
        _, service = self.make_service()
        issued = service.create_invitation("a@example.com", "t1", "viewer", "admin")
        with self.assertRaises(StateImportError):
            service.replace_all([issued.invitation, issued.invitation])
        with self.assertRaises(StateImportError):
            service.replace_all([issued.invitation, "not-an-invitation"])  # type: ignore[list-item]

    def test_import_rejects_duplicate_token_hash(self) -> None:
        _, service = self.make_service()
        issued = service.create_invitation("a@example.com", "t1", "viewer", "admin")
        item = issued.invitation.to_dict()
        duplicate_hash = dict(item, id="inv-other")
        with self.assertRaises(StateImportError):
            service.import_state({"invitations": [item, duplicate_hash]})

    def test_invitation_model_requires_hash_even_from_state(self) -> None:
        _, service = self.make_service()
        issued = service.create_invitation("a@example.com", "t1", "viewer", "admin")
        raw = issued.invitation.to_dict()
        raw["token_hash"] = issued.token
        with self.assertRaises(StateImportError):
            service.import_state({"invitations": [raw]})
        self.assertIsInstance(Invitation.from_dict(issued.invitation.to_dict()), Invitation)


if __name__ == "__main__":
    unittest.main()

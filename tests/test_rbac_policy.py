"""Standard-library tests for RBAC inheritance, evaluation, and traces."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

from flowforge.rbac import (
    AccessDecision,
    AccessRequest,
    AssignmentExpiredError,
    AssignmentNotFoundError,
    DuplicateAssignmentError,
    DuplicateRoleError,
    InMemoryRbacStore,
    InvalidPermissionError,
    Permission,
    PolicyEngine,
    RbacValidationError,
    Role,
    RoleAssignment,
    RoleCycleError,
    RoleDepthExceededError,
    UnknownRoleError,
)

UTC = timezone.utc
T0 = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)


def role(role_id: str, permissions: set[str] | frozenset[str] = frozenset(), *parents: str) -> Role:
    return Role(
        id=role_id,
        name=role_id.title(),
        permissions=frozenset(permissions),
        parent_role_ids=frozenset(parents),
    )


def assignment(
    subject_id: str = "alice",
    role_id: str = "viewer",
    tenant_id: str = "tenant-1",
    workspace_id: str | None = None,
    *,
    expires_at: datetime | None = None,
) -> RoleAssignment:
    return RoleAssignment(
        subject_id=subject_id,
        role_id=role_id,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        granted_by="admin",
        granted_at=T0,
        expires_at=expires_at,
    )


def permissions(*values: str) -> frozenset[Permission]:
    return frozenset(Permission(value) for value in values)


class RoleRegistrationTests(unittest.TestCase):
    def test_register_and_lookup_role(self) -> None:
        engine = PolicyEngine()
        reviewer = role("reviewer", {"workflow:read"}, "viewer")
        engine.register_role(role("viewer", {"workspace:read"}))
        self.assertEqual(engine.register_role(reviewer), reviewer)
        self.assertEqual(engine.require_role("reviewer"), reviewer)
        self.assertEqual(engine.get_role("reviewer"), reviewer)
        self.assertEqual(engine.list_roles(), (engine.get_role("reviewer"), engine.get_role("viewer")))

    def test_register_role_rejects_duplicate(self) -> None:
        engine = PolicyEngine()
        engine.register_role(role("viewer"))
        with self.assertRaises(DuplicateRoleError) as context:
            engine.register_role(role("viewer"))
        self.assertEqual(context.exception.role_id, "viewer")
        self.assertEqual(context.exception.code, "DUPLICATE_ROLE")

    def test_register_role_rejects_non_role(self) -> None:
        engine = PolicyEngine()
        with self.assertRaises(RbacValidationError):
            engine.register_role("viewer")  # type: ignore[arg-type]

    def test_register_role_rejects_unknown_parent(self) -> None:
        engine = PolicyEngine()
        with self.assertRaises(UnknownRoleError) as context:
            engine.register_role(role("editor", set(), "missing"))
        self.assertEqual(context.exception.role_id, "missing")
        self.assertEqual(context.exception.parent_of, "editor")
        self.assertEqual(context.exception.operation, "resolve_parent")
        self.assertIsNone(engine.get_role("editor"))

    def test_register_roles_is_atomic_on_missing_parent(self) -> None:
        engine = PolicyEngine()
        with self.assertRaises(UnknownRoleError):
            engine.register_roles([role("viewer"), role("editor", set(), "ghost")])
        self.assertEqual(engine.list_roles(), ())

    def test_register_roles_batch_supports_parent_order(self) -> None:
        engine = PolicyEngine()
        child = role("editor", {"workflow:write"}, "viewer")
        parent = role("viewer", {"workflow:read"})
        self.assertEqual(engine.register_roles([child, parent]), (child, parent))
        self.assertEqual(engine.transitive_roles("editor"), frozenset({"editor", "viewer"}))

    def test_register_roles_rejects_duplicate_in_batch(self) -> None:
        engine = PolicyEngine()
        with self.assertRaises(DuplicateRoleError):
            engine.register_roles([role("viewer"), role("viewer")])
        self.assertEqual(engine.list_roles(), ())

    def test_register_roles_rejects_existing_duplicate(self) -> None:
        engine = PolicyEngine(roles=[role("viewer")])
        with self.assertRaises(DuplicateRoleError):
            engine.register_roles([role("other"), role("viewer")])
        self.assertIsNone(engine.get_role("other"))

    def test_replace_roles_is_atomic(self) -> None:
        engine = PolicyEngine(roles=[role("viewer")])
        with self.assertRaises(UnknownRoleError):
            engine.replace_roles([role("editor", set(), "missing")])
        self.assertIsNotNone(engine.get_role("viewer"))
        engine.replace_roles([role("new")])
        self.assertEqual(engine.transitive_roles("new"), frozenset({"new"}))
        self.assertIsNone(engine.get_role("viewer"))

    def test_require_unknown_role_raises_structured_error(self) -> None:
        engine = PolicyEngine()
        with self.assertRaises(UnknownRoleError) as context:
            engine.require_role("ghost")
        self.assertEqual(context.exception.role_id, "ghost")
        self.assertEqual(context.exception.operation, "lookup")
        self.assertEqual(context.exception.details["role_id"], "ghost")

    def test_validate_inheritance_detects_invalid_stored_graph(self) -> None:
        engine = PolicyEngine()
        engine.store.save_role(role("broken", set(), "missing"))
        with self.assertRaises(UnknownRoleError):
            engine.validate_inheritance()

    def test_constructor_validates_depth_and_clock(self) -> None:
        for value in (-1, "2", True, None):
            with self.subTest(value=value):
                with self.assertRaises(RbacValidationError):
                    PolicyEngine(max_depth=value)  # type: ignore[arg-type]
        with self.assertRaises(RbacValidationError):
            PolicyEngine(clock="now")  # type: ignore[arg-type]

    def test_constructor_rejects_invalid_assignment_items(self) -> None:
        with self.assertRaises(RbacValidationError):
            PolicyEngine(assignments=["bad"])  # type: ignore[list-item]


class InheritanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = PolicyEngine(
            roles=[
                role("base", {"workspace:read"}),
                role("viewer", {"workflow:read"}, "base"),
                role("editor", {"workflow:write"}, "viewer"),
                role("admin", {"member:write"}, "editor"),
            ]
        )

    def test_direct_closure(self) -> None:
        self.assertEqual(self.engine.resolve_role("base"), (self.engine.get_role("base"),))

    def test_transitive_closure_order_and_membership(self) -> None:
        chain = self.engine.resolve_role("admin")
        self.assertEqual([item.id for item in chain], ["admin", "editor", "viewer", "base"])
        self.assertEqual(
            self.engine.transitive_roles("admin"),
            frozenset({"admin", "editor", "viewer", "base"}),
        )

    def test_diamond_inheritance_is_deduplicated(self) -> None:
        engine = PolicyEngine(
            roles=[
                role("root", {"workspace:read"}),
                role("left", {"workflow:read"}, "root"),
                role("right", {"run:read"}, "root"),
                role("combined", set(), "left", "right"),
            ]
        )
        ids = [item.id for item in engine.resolve_role("combined")]
        self.assertEqual(ids, ["combined", "left", "root", "right"])
        self.assertEqual(len(ids), len(set(ids)))

    def test_inherited_permissions_flow_down_chain(self) -> None:
        self.engine.add_assignment(assignment(role_id="admin"))
        self.assertTrue(self.engine.check(AccessRequest("alice", "workspace:read", "tenant-1")).allowed)
        self.assertTrue(self.engine.check(AccessRequest("alice", "workflow:read", "tenant-1")).allowed)
        self.assertTrue(self.engine.check(AccessRequest("alice", "workflow:write", "tenant-1")).allowed)
        self.assertTrue(self.engine.check(AccessRequest("alice", "member:write", "tenant-1")).allowed)

    def test_child_does_not_grant_parent_permissions(self) -> None:
        self.engine.add_assignment(assignment(role_id="viewer"))
        decision = self.engine.check(AccessRequest("alice", "workflow:write", "tenant-1"))
        self.assertFalse(decision.allowed)

    def test_resolve_unknown_role_raises(self) -> None:
        with self.assertRaises(UnknownRoleError) as context:
            self.engine.resolve_role("missing")
        self.assertEqual(context.exception.operation, "resolve")

    def test_self_cycle_detected(self) -> None:
        with self.assertRaises(RbacValidationError) as context:
            role("selfish", set(), "selfish")
        self.assertEqual(context.exception.reason, "self_inheritance")

    def test_two_role_cycle_detected(self) -> None:
        engine = PolicyEngine()
        engine.store.save_role(role("a", set(), "b"))
        engine.store.save_role(role("b", set(), "a"))
        with self.assertRaises(RoleCycleError) as context:
            engine.validate_inheritance()
        self.assertEqual(context.exception.cycle, ("a", "b", "a"))
        self.assertEqual(context.exception.details["cycle"], ["a", "b", "a"])

    def test_three_role_cycle_detected(self) -> None:
        engine = PolicyEngine()
        engine.store.save_role(role("a", set(), "b"))
        engine.store.save_role(role("b", set(), "c"))
        engine.store.save_role(role("c", set(), "a"))
        with self.assertRaises(RoleCycleError) as context:
            engine.validate_inheritance()
        self.assertEqual(context.exception.cycle, ("a", "b", "c", "a"))

    def test_cycle_through_branching_parents_detected(self) -> None:
        engine = PolicyEngine()
        engine.store.save_role(role("root", {"a:b"}, "left", "right"))
        engine.store.save_role(role("left", set(), "mid"))
        engine.store.save_role(role("mid", set(), "root"))
        engine.store.save_role(role("right", set(), "root"))
        with self.assertRaises(RoleCycleError):
            engine.validate_inheritance()

    def test_cycle_in_stored_graph_is_rejected(self) -> None:
        engine = PolicyEngine()
        engine.store.save_role(role("a", set(), "b"))
        engine.store.save_role(role("b"))
        with self.assertRaises(RoleCycleError):
            engine.replace_roles([role("a", set(), "b"), role("b", set(), "a")])
        self.assertEqual(len(engine.list_roles()), 2)

    def test_depth_limit_allows_chain_at_limit(self) -> None:
        engine = PolicyEngine(max_depth=2, roles=[role("a"), role("b", set(), "a"), role("c", set(), "b")])
        self.assertEqual(len(engine.resolve_role("c")), 3)

    def test_depth_limit_rejects_chain_over_limit(self) -> None:
        with self.assertRaises(RoleDepthExceededError) as context:
            PolicyEngine(
                max_depth=2,
                roles=[role("a"), role("b", set(), "a"), role("c", set(), "b"), role("d", set(), "c")],
            )
        self.assertEqual(context.exception.max_depth, 2)
        self.assertEqual(context.exception.role_id, "d")
        self.assertIn("a", context.exception.chain)

    def test_zero_depth_allows_only_leaf_roles(self) -> None:
        engine = PolicyEngine(max_depth=0, roles=[role("leaf")])
        self.assertEqual(len(engine.resolve_role("leaf")), 1)
        with self.assertRaises(RoleDepthExceededError):
            PolicyEngine(max_depth=0, roles=[role("parent"), role("child", set(), "parent")])

    def test_adding_parent_that_creates_cycle_is_rejected_atomically(self) -> None:
        engine = PolicyEngine(roles=[role("a")])
        with self.assertRaises(UnknownRoleError):
            engine.register_role(role("b", set(), "missing"))
        self.assertIsNone(engine.get_role("b"))


class AssignmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = PolicyEngine(
            roles=[role("viewer", {"workflow:read"}), role("editor", {"workflow:write"})]
        )

    def test_add_get_and_list_assignment(self) -> None:
        item = assignment(role_id="viewer")
        self.assertEqual(self.engine.add_assignment(item), item)
        self.assertEqual(
            self.engine.get_assignment(
                subject_id="alice",
                role_id="viewer",
                tenant_id="tenant-1",
            ),
            item,
        )
        self.assertEqual(self.engine.list_assignments(), (item,))

    def test_assign_role_alias(self) -> None:
        item = assignment(role_id="viewer")
        self.engine.assign_role(item)
        self.assertEqual(self.engine.list_assignments(subject_id="alice"), (item,))

    def test_duplicate_assignment_rejected(self) -> None:
        self.engine.add_assignment(assignment(role_id="viewer"))
        with self.assertRaises(DuplicateAssignmentError) as context:
            self.engine.add_assignment(assignment(role_id="viewer"))
        self.assertEqual(context.exception.subject_id, "alice")
        self.assertEqual(context.exception.role_id, "viewer")
        self.assertEqual(context.exception.tenant_id, "tenant-1")
        self.assertEqual(context.exception.code, "DUPLICATE_ASSIGNMENT")

    def test_same_role_different_scope_is_allowed(self) -> None:
        self.engine.add_assignment(assignment(role_id="viewer", tenant_id="tenant-1"))
        self.engine.add_assignment(assignment(role_id="viewer", tenant_id="tenant-2"))
        self.engine.add_assignment(assignment(role_id="viewer", tenant_id="tenant-1", workspace_id="ws-1"))
        self.engine.add_assignment(assignment(role_id="viewer", tenant_id="tenant-1", workspace_id="ws-2"))
        self.assertEqual(len(self.engine.list_assignments(include_expired=True)), 4)

    def test_assignment_unknown_role_rejected(self) -> None:
        with self.assertRaises(UnknownRoleError) as context:
            self.engine.add_assignment(assignment(role_id="ghost"))
        self.assertEqual(context.exception.operation, "assign")

    def test_assignment_rejects_non_model(self) -> None:
        with self.assertRaises(RbacValidationError):
            self.engine.add_assignment("bad")  # type: ignore[arg-type]

    def test_revoke_assignment(self) -> None:
        item = self.engine.add_assignment(assignment(role_id="viewer"))
        self.assertEqual(
            self.engine.revoke_assignment(
                subject_id="alice",
                role_id="viewer",
                tenant_id="tenant-1",
            ),
            item,
        )
        self.assertEqual(self.engine.list_assignments(), ())

    def test_revoke_missing_assignment(self) -> None:
        with self.assertRaises(AssignmentNotFoundError) as context:
            self.engine.revoke_assignment(
                subject_id="alice",
                role_id="viewer",
                tenant_id="tenant-1",
            )
        self.assertEqual(context.exception.code, "ASSIGNMENT_NOT_FOUND")
        self.assertEqual(context.exception.details["subject_id"], "alice")

    def test_require_active_assignment_success(self) -> None:
        item = self.engine.add_assignment(
            assignment(role_id="viewer", expires_at=T0 + timedelta(minutes=10))
        )
        self.assertEqual(
            self.engine.require_active_assignment(
                subject_id="alice",
                role_id="viewer",
                tenant_id="tenant-1",
                now=T0 + timedelta(minutes=9),
            ),
            item,
        )

    def test_require_active_assignment_exact_expiry_raises(self) -> None:
        expires = T0 + timedelta(minutes=10)
        self.engine.add_assignment(assignment(role_id="viewer", expires_at=expires))
        with self.assertRaises(AssignmentExpiredError) as context:
            self.engine.require_active_assignment(
                subject_id="alice",
                role_id="viewer",
                tenant_id="tenant-1",
                now=expires,
            )
        self.assertEqual(context.exception.expires_at, expires)
        self.assertEqual(context.exception.workspace_id, None)
        self.assertEqual(context.exception.code, "ASSIGNMENT_EXPIRED")

    def test_require_active_assignment_missing_raises(self) -> None:
        with self.assertRaises(AssignmentNotFoundError):
            self.engine.require_active_assignment(
                subject_id="alice",
                role_id="viewer",
                tenant_id="tenant-1",
            )

    def test_list_assignments_filters_and_expired(self) -> None:
        active = assignment("alice", "viewer", "tenant-1")
        expired = assignment(
            "bob",
            "viewer",
            "tenant-1",
            expires_at=T0 + timedelta(seconds=30),
        )
        other_tenant = assignment("alice", "viewer", "tenant-2")
        self.engine.add_assignment(active)
        self.engine.add_assignment(expired)
        self.engine.add_assignment(other_tenant)
        self.assertEqual(
            self.engine.list_assignments(subject_id="alice"),
            (active, other_tenant),
        )
        self.assertEqual(
            self.engine.list_assignments(tenant_id="tenant-1"),
            (active, expired),
        )
        self.assertEqual(
            self.engine.list_assignments(
                tenant_id="tenant-1",
                include_expired=False,
                now=T0 + timedelta(seconds=30),
            ),
            (active,),
        )

    def test_workspace_filter_only_matches_workspace_assignment(self) -> None:
        workspace_item = assignment("alice", "viewer", "tenant-1", workspace_id="ws-1")
        tenant_item = assignment("alice", "viewer", "tenant-1")
        self.engine.add_assignment(workspace_item)
        self.engine.add_assignment(tenant_item)
        self.assertEqual(
            self.engine.list_assignments(
                tenant_id="tenant-1",
                workspace_id="ws-1",
            ),
            (workspace_item,),
        )


class PolicyEvaluationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = PolicyEngine(
            roles=[
                role("viewer", {"workflow:read", "run:read"}),
                role("editor", {"workflow:write", "run:execute"}, "viewer"),
                role("wildcard", {"workflow:*"}),
                role("reader", {"*:read"}),
                role("owner_all", {"*:*"}),
            ]
        )
        self.engine._clock = lambda: T0

    def add(self, role_id: str = "viewer", subject: str = "alice", tenant: str = "tenant-1", **kwargs) -> RoleAssignment:
        workspace_id = kwargs.pop("workspace_id", None)
        item = assignment(subject, role_id, tenant, workspace_id, **kwargs)
        return self.engine.add_assignment(item)

    def decide(self, permission: str, *, subject: str = "alice", tenant: str = "tenant-1", owner: str | None = None, workspace: str | None = None, context: dict | None = None) -> AccessDecision:
        request = AccessRequest(
            subject_id=subject,
            permission=permission,
            tenant_id=tenant,
            resource_owner_id=owner,
            workspace_id=workspace,
            context=context or {},
        )
        return self.engine.explain(request)

    def test_exact_permission_allowed(self) -> None:
        self.add("viewer")
        decision = self.decide("workflow:read")
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.evaluated_at, T0)
        self.assertIn("allowed by", decision.reason)

    def test_unmatched_permission_denied(self) -> None:
        self.add("viewer")
        decision = self.decide("workflow:write")
        self.assertFalse(decision.allowed)
        self.assertIn("no active role grants permission", decision.reason)

    def test_resource_wildcard_allows_actions(self) -> None:
        self.add("wildcard")
        self.assertTrue(self.decide("workflow:read").allowed)
        self.assertTrue(self.decide("workflow:delete").allowed)
        self.assertFalse(self.decide("run:delete").allowed)

    def test_action_wildcard_allows_resources(self) -> None:
        self.add("reader")
        self.assertTrue(self.decide("workflow:read").allowed)
        self.assertTrue(self.decide("run:read").allowed)
        self.assertFalse(self.decide("workflow:write").allowed)

    def test_global_wildcard_allows_everything(self) -> None:
        self.add("owner_all")
        for permission in ("workflow:read", "workflow:delete", "workspace:delete", "plugin:install"):
            with self.subTest(permission=permission):
                self.assertTrue(self.decide(permission).allowed)

    def test_no_assignments_denied(self) -> None:
        decision = self.decide("workflow:read")
        self.assertFalse(decision.allowed)
        self.assertIn("no role assignments", decision.reason)

    def test_assignment_for_another_subject_denied(self) -> None:
        self.add("viewer", subject="bob")
        decision = self.decide("workflow:read", subject="alice")
        self.assertFalse(decision.allowed)
        self.assertIn("no role assignments", decision.reason)

    def test_tenant_isolation_exact(self) -> None:
        self.add("viewer", tenant="tenant-1")
        self.assertTrue(self.decide("workflow:read", tenant="tenant-1").allowed)
        self.assertFalse(self.decide("workflow:read", tenant="tenant-2").allowed)

    def test_tenant_isolation_does_not_leak_trace_roles(self) -> None:
        self.add("viewer", tenant="tenant-2")
        decision = self.decide("workflow:read", tenant="tenant-1")
        self.assertFalse(decision.allowed)
        self.assertFalse(any("role 'viewer' considered" in item for item in decision.matched_rules))

    def test_workspace_scope_matches_same_workspace(self) -> None:
        self.add("viewer", workspace_id="ws-1")
        self.assertTrue(self.decide("workflow:read", workspace="ws-1").allowed)
        self.assertFalse(self.decide("workflow:read", workspace="ws-2").allowed)
        self.assertFalse(self.decide("workflow:read").allowed)

    def test_tenant_wide_assignment_covers_any_workspace(self) -> None:
        self.add("viewer")
        self.assertTrue(self.decide("workflow:read", workspace="ws-1").allowed)
        self.assertTrue(self.decide("workflow:read", workspace="ws-2").allowed)
        self.assertTrue(self.decide("workflow:read").allowed)

    def test_workspace_and_tenant_scoped_assignments_union(self) -> None:
        self.add("viewer")
        self.add("editor", workspace_id="ws-1")
        self.assertTrue(self.decide("workflow:write", workspace="ws-1").allowed)
        self.assertFalse(self.decide("workflow:write", workspace="ws-2").allowed)
        self.assertTrue(self.decide("workflow:read", workspace="ws-2").allowed)

    def test_multiple_roles_union_permissions(self) -> None:
        self.add("viewer")
        self.add("editor")
        self.assertTrue(self.decide("workflow:read").allowed)
        self.assertTrue(self.decide("workflow:write").allowed)
        self.assertTrue(self.decide("run:execute").allowed)

    def test_expiry_boundary_before(self) -> None:
        expires = T0 + timedelta(minutes=5)
        self.add("viewer", expires_at=expires)
        request = AccessRequest("alice", "workflow:read", "tenant-1")
        decision = self.engine.explain(request, now=expires - timedelta(microseconds=1))
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.evaluated_at, expires - timedelta(microseconds=1))

    def test_expiry_boundary_exact_instant(self) -> None:
        expires = T0 + timedelta(minutes=5)
        self.add("viewer", expires_at=expires)
        decision = self.engine.explain(
            AccessRequest("alice", "workflow:read", "tenant-1"),
            now=expires,
        )
        self.assertFalse(decision.allowed)
        self.assertIn("expired", " ".join(decision.matched_rules))
        self.assertIn("all matching role assignments are expired", decision.reason)

    def test_expiry_boundary_after(self) -> None:
        expires = T0 + timedelta(minutes=5)
        self.add("viewer", expires_at=expires)
        decision = self.engine.explain(
            AccessRequest("alice", "workflow:read", "tenant-1"),
            now=expires + timedelta(seconds=1),
        )
        self.assertFalse(decision.allowed)

    def test_expired_assignment_plus_active_assignment(self) -> None:
        self.add("viewer", expires_at=T0 + timedelta(minutes=1))
        self.add("reader")
        decision = self.engine.explain(
            AccessRequest("alice", "workflow:read", "tenant-1"),
            now=T0 + timedelta(minutes=2),
        )
        self.assertTrue(decision.allowed)
        self.assertIn("expired", " ".join(decision.matched_rules))

    def test_check_alias_matches_explain(self) -> None:
        self.add("viewer")
        request = AccessRequest("alice", "workflow:read", "tenant-1")
        self.assertEqual(self.engine.check(request), self.engine.explain(request))

    def test_explain_rejects_non_request(self) -> None:
        with self.assertRaises(RbacValidationError):
            self.engine.explain("request")  # type: ignore[arg-type]

    def test_explain_accepts_explicit_naive_now(self) -> None:
        self.add("viewer")
        decision = self.engine.explain(
            AccessRequest("alice", "workflow:read", "tenant-1"),
            now=datetime(2026, 12, 31, 12, 0),
        )
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.evaluated_at, T0)


class DenyPrecedenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = PolicyEngine(
            roles=[
                role("base_allow", {"workflow:*", "run:read"}),
                role("explicit_deny", {"!workflow:delete", "run:execute"}),
                role("deny_set", {"workflow:*"}, "base_allow"),
            ],
        )
        self.deny_set = Role(
            id="deny_set",
            name="Deny Set",
            permissions=frozenset({"workflow:*"}),
            denied_permissions=frozenset({"workflow:delete"}),
            parent_role_ids=frozenset({"base_allow"}),
        )
        self.engine.replace_roles(
            [
                role("base_allow", {"workflow:*", "run:read"}),
                role("explicit_deny", {"!workflow:delete", "run:execute"}),
                self.deny_set,
                role("child_allow", {"workflow:delete"}, "base_allow"),
            ]
        )

    def test_explicit_deny_overrides_later_allow(self) -> None:
        self.engine.add_assignment(assignment(role_id="child_allow"))
        self.engine.add_assignment(assignment(role_id="explicit_deny"))
        decision = self.engine.check(AccessRequest("alice", "workflow:delete", "tenant-1"))
        self.assertFalse(decision.allowed)
        self.assertIn("explicit deny overrides allow", decision.reason)

    def test_explicit_deny_overrides_earlier_allow(self) -> None:
        self.engine.add_assignment(assignment(role_id="explicit_deny"))
        self.engine.add_assignment(assignment(role_id="child_allow"))
        decision = self.engine.check(AccessRequest("alice", "workflow:delete", "tenant-1"))
        self.assertFalse(decision.allowed)

    def test_explicit_deny_field_overrides_allow(self) -> None:
        self.engine.add_assignment(assignment(role_id="deny_set"))
        decision = self.engine.check(AccessRequest("alice", "workflow:delete", "tenant-1"))
        self.assertFalse(decision.allowed)
        self.assertTrue(self.engine.check(AccessRequest("alice", "workflow:read", "tenant-1")).allowed)

    def test_explicit_deny_does_not_cross_tenant(self) -> None:
        self.engine.add_assignment(assignment(role_id="explicit_deny", tenant_id="tenant-1"))
        self.engine.add_assignment(assignment(role_id="base_allow", tenant_id="tenant-2"))
        decision = self.engine.check(AccessRequest("alice", "workflow:delete", "tenant-2"))
        self.assertTrue(decision.allowed)

    def test_explicit_deny_does_not_cross_subject(self) -> None:
        self.engine.add_assignment(assignment("alice", "explicit_deny"))
        self.engine.add_assignment(assignment("bob", "base_allow"))
        self.assertTrue(self.engine.check(AccessRequest("bob", "workflow:delete", "tenant-1")).allowed)
        self.assertFalse(self.engine.check(AccessRequest("alice", "workflow:delete", "tenant-1")).allowed)

    def test_deny_wildcard_overrides_specific_allow(self) -> None:
        engine = PolicyEngine(
            roles=[
                role("allow", {"workflow:delete"}),
                role("deny_all_workflows", {"workflow:*", "!workflow:*"}),
            ]
        )
        engine.add_assignment(assignment(role_id="allow"))
        engine.add_assignment(assignment(role_id="deny_all_workflows"))
        self.assertFalse(engine.check(AccessRequest("alice", "workflow:delete", "tenant-1")).allowed)

    def test_deny_does_not_affect_other_resources(self) -> None:
        self.engine.add_assignment(assignment(role_id="deny_set"))
        self.assertTrue(self.engine.check(AccessRequest("alice", "run:read", "tenant-1")).allowed)

    def test_matched_rules_include_allow_and_deny(self) -> None:
        self.engine.add_assignment(assignment(role_id="deny_set"))
        decision = self.engine.check(AccessRequest("alice", "workflow:delete", "tenant-1"))
        joined = "\n".join(decision.matched_rules)
        self.assertIn("allow matched", joined)
        self.assertIn("explicit deny matched", joined)
        self.assertTrue(decision.matched_rules)

    def test_effective_permissions_removes_denied_permission(self) -> None:
        self.engine.add_assignment(assignment(role_id="deny_set"))
        effective = self.engine.effective_permissions("alice", "tenant-1")
        self.assertIn(Permission("workflow:*"), effective)
        self.assertNotIn(Permission("workflow:delete"), effective)
        self.assertIn(Permission("run:read"), effective)

    def test_effective_permissions_respects_expiry_and_tenant(self) -> None:
        self.engine.add_assignment(assignment(role_id="base_allow", expires_at=T0 + timedelta(minutes=1)))
        self.engine.add_assignment(assignment(role_id="deny_set", tenant_id="tenant-2"))
        self.assertEqual(len(self.engine.effective_permissions("alice", "tenant-1", T0)), 2)
        self.assertEqual(
            self.engine.effective_permissions("alice", "tenant-1", T0 + timedelta(minutes=1)),
            frozenset(),
        )
        self.assertEqual(
            self.engine.effective_permissions("alice", "tenant-2", T0),
            permissions("run:read", "workflow:*"),
        )

    def test_effective_permissions_inherits_parent_grants(self) -> None:
        engine = PolicyEngine(
            roles=[
                role("parent", {"workflow:read", "!run:execute"}),
                role("child", {"workflow:write"}, "parent"),
            ]
        )
        engine.add_assignment(assignment(role_id="child"))
        self.assertEqual(
            engine.effective_permissions("alice", "tenant-1"),
            permissions("workflow:read", "workflow:write"),
        )

    def test_effective_permissions_validates_identifiers(self) -> None:
        with self.assertRaises(RbacValidationError):
            self.engine.effective_permissions("bad id", "tenant-1")
        with self.assertRaises(RbacValidationError):
            self.engine.effective_permissions("alice", "bad id")


class OwnerOnlyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = PolicyEngine(
            roles=[
                role("own_reader", {"workflow:read:own"}),
                role("own_all", {"workflow:*:own"}),
                role("own_wildcard", {"*:*:own"}),
                role("general", {"workflow:read"}),
                role("global", {"*:*"}),
            ]
        )

    def check(self, permission: str, owner: str | None, role_id: str = "own_reader", subject: str = "alice") -> AccessDecision:
        self.engine.store.save_assignment(assignment(subject, role_id), overwrite=True)
        return self.engine.check(
            AccessRequest(subject, permission, "tenant-1", resource_owner_id=owner)
        )

    def test_own_permission_allowed_for_owner(self) -> None:
        decision = self.check("workflow:read:own", "alice")
        self.assertTrue(decision.allowed)

    def test_own_permission_denied_for_non_owner(self) -> None:
        decision = self.check("workflow:read:own", "bob")
        self.assertFalse(decision.allowed)

    def test_own_permission_denied_without_owner(self) -> None:
        decision = self.check("workflow:read:own", None)
        self.assertFalse(decision.allowed)

    def test_own_grant_does_not_allow_general_request(self) -> None:
        self.assertFalse(self.check("workflow:read", "alice", role_id="own_reader").allowed)

    def test_own_grant_does_not_allow_other_action(self) -> None:
        self.assertFalse(self.check("workflow:delete:own", "alice", role_id="own_reader").allowed)

    def test_own_wildcard_action_allows_owned_actions(self) -> None:
        self.assertTrue(self.check("workflow:write:own", "alice", role_id="own_all").allowed)
        self.assertTrue(self.check("workflow:delete:own", "alice", role_id="own_all").allowed)
        self.assertFalse(self.check("workflow:write:own", "bob", role_id="own_all").allowed)

    def test_own_global_wildcard(self) -> None:
        self.assertTrue(self.check("workspace:write:own", "alice", role_id="own_wildcard").allowed)
        self.assertFalse(self.check("workspace:write:own", "bob", role_id="own_wildcard").allowed)

    def test_general_grant_covers_own_request_for_owner(self) -> None:
        self.assertTrue(self.check("workflow:read:own", "alice", role_id="general").allowed)
        self.assertFalse(self.check("workflow:read:own", "bob", role_id="general").allowed)

    def test_global_grant_covers_own_request(self) -> None:
        self.assertTrue(self.check("workflow:read:own", "alice", role_id="global").allowed)
        self.assertTrue(self.check("workflow:publish:own", "alice", role_id="global").allowed)

    def test_non_own_subject_access_denied_by_policy(self) -> None:
        self.engine.add_assignment(assignment("alice", "own_reader"))
        allowed = self.engine.check(
            AccessRequest(
                "alice",
                "workflow:read:own",
                "tenant-1",
                resource_owner_id="alice",
            )
        )
        denied = self.engine.check(
            AccessRequest(
                "alice",
                "workflow:read:own",
                "tenant-1",
                resource_owner_id="bob",
            )
        )
        self.assertTrue(allowed.allowed)
        self.assertFalse(denied.allowed)

    def test_trace_explains_owner_failure(self) -> None:
        decision = self.check("workflow:read:own", "bob")
        joined = "\n".join(decision.matched_rules)
        self.assertIn("failed owner-only condition", joined)
        self.assertIn("requires subject 'alice' to own the resource", decision.reason)


class TraceAndScopeContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = PolicyEngine(
            roles=[
                role("viewer", {"workflow:read", "run:read"}),
                role("editor", {"workflow:write"}, "viewer"),
            ]
        )

    def test_trace_lists_assignments_roles_and_considered_permissions(self) -> None:
        self.engine.add_assignment(assignment(role_id="editor"))
        decision = self.engine.check(AccessRequest("alice", "workflow:write", "tenant-1"))
        trace = decision.matched_rules
        self.assertIn("assignment 'editor' scope=* active granted_by='admin'", trace[0])
        self.assertIn("role 'editor' considered (direct)", trace)
        self.assertIn("role 'viewer' considered (inherited from 'editor')", trace)
        self.assertTrue(any("'workflow:write': allow matched" in item for item in trace))
        self.assertTrue(any("'workflow:read' did not match 'workflow:write'" in item for item in trace))
        self.assertTrue(trace[-1].startswith("decision allowed:"))

    def test_trace_for_denied_no_assignment(self) -> None:
        decision = self.engine.check(AccessRequest("alice", "workflow:read", "tenant-1"))
        self.assertEqual(len(decision.matched_rules), 1)
        self.assertIn("decision denied: no role assignments", decision.matched_rules[0])

    def test_trace_skips_other_tenants_without_role_details(self) -> None:
        self.engine.add_assignment(assignment(role_id="viewer", tenant_id="tenant-2"))
        decision = self.engine.check(AccessRequest("alice", "workflow:read", "tenant-1"))
        self.assertFalse(any("role 'viewer'" in item for item in decision.matched_rules))

    def test_trace_workspace_scope_mismatch(self) -> None:
        self.engine.add_assignment(assignment(role_id="viewer", workspace_id="ws-1"))
        decision = self.engine.check(
            AccessRequest("alice", "workflow:read", "tenant-1", workspace_id="ws-2")
        )
        joined = "\n".join(decision.matched_rules)
        self.assertIn("workspace scope 'ws-1' != 'ws-2'", joined)
        self.assertFalse(decision.allowed)

    def test_trace_workspace_assignment_without_request_workspace(self) -> None:
        self.engine.add_assignment(assignment(role_id="viewer", workspace_id="ws-1"))
        decision = self.engine.check(AccessRequest("alice", "workflow:read", "tenant-1"))
        joined = "\n".join(decision.matched_rules)
        self.assertIn("request has no workspace", joined)
        self.assertFalse(decision.allowed)

    def test_trace_expired_assignment_includes_timestamps(self) -> None:
        expires = T0 + timedelta(minutes=1)
        self.engine.add_assignment(assignment(role_id="viewer", expires_at=expires))
        decision = self.engine.check(
            AccessRequest("alice", "workflow:read", "tenant-1"),
            now=expires,
        )
        joined = "\n".join(decision.matched_rules)
        self.assertIn("expired:", joined)
        self.assertIn(expires.isoformat(), joined)
        self.assertIn("all matching role assignments are expired", decision.reason)

    def test_trace_denies_unmatched_existing_assignment(self) -> None:
        self.engine.add_assignment(assignment(role_id="viewer"))
        decision = self.engine.check(AccessRequest("alice", "workflow:write", "tenant-1"))
        joined = "\n".join(decision.matched_rules)
        self.assertIn("no active role grants permission 'workflow:write'", decision.reason)
        self.assertIn("role 'viewer' considered", joined)

    def test_context_tenant_mismatch_denies(self) -> None:
        self.engine.add_assignment(assignment(role_id="viewer"))
        request = AccessRequest(
            "alice",
            "workflow:read",
            "tenant-1",
            context={"tenant_id": "tenant-2"},
        )
        decision = self.engine.check(request)
        self.assertFalse(decision.allowed)
        self.assertIn("context tenant scope", decision.reason)

    def test_context_tenant_match_allows(self) -> None:
        self.engine.add_assignment(assignment(role_id="viewer"))
        request = AccessRequest(
            "alice",
            "workflow:read",
            "tenant-1",
            context={"tenant_id": "tenant-1"},
        )
        self.assertTrue(self.engine.check(request).allowed)

    def test_context_workspace_mismatch_denies(self) -> None:
        self.engine.add_assignment(assignment(role_id="viewer"))
        request = AccessRequest(
            "alice",
            "workflow:read",
            "tenant-1",
            workspace_id="ws-1",
            context={"workspace_id": "ws-2"},
        )
        decision = self.engine.check(request)
        self.assertFalse(decision.allowed)
        self.assertIn("context workspace scope", decision.reason)

    def test_context_workspace_without_request_workspace_does_not_conflict(self) -> None:
        self.engine.add_assignment(assignment(role_id="viewer"))
        request = AccessRequest(
            "alice",
            "workflow:read",
            "tenant-1",
            context={"workspace_id": "ws-1"},
        )
        self.assertTrue(self.engine.check(request).allowed)

    def test_decision_and_trace_are_immutable(self) -> None:
        self.engine.add_assignment(assignment(role_id="viewer"))
        decision = self.engine.check(AccessRequest("alice", "workflow:read", "tenant-1"))
        self.assertIsInstance(decision.matched_rules, tuple)
        with self.assertRaises(FrozenInstanceError):
            decision.allowed = False  # type: ignore[misc]


class StoreTests(unittest.TestCase):
    def test_store_role_crud(self) -> None:
        store = InMemoryRbacStore()
        viewer = role("viewer")
        store.save_role(viewer)
        self.assertEqual(store.get_role("viewer"), viewer)
        with self.assertRaises(DuplicateRoleError):
            store.save_role(viewer)
        store.save_role(role("viewer", {"workflow:read"}), overwrite=True)
        self.assertIn(Permission("workflow:read"), store.get_role("viewer").permissions)
        self.assertTrue(store.delete_role("viewer"))
        self.assertFalse(store.delete_role("viewer"))

    def test_store_assignment_crud_and_sorting(self) -> None:
        store = InMemoryRbacStore()
        beta = assignment("bob", "viewer", "tenant-2")
        alpha = assignment("alice", "editor", "tenant-1")
        store.save_assignment(beta)
        store.save_assignment(alpha)
        self.assertEqual(store.list_assignments(), (alpha, beta))
        self.assertEqual(store.get_assignment(subject_id="alice", role_id="editor", tenant_id="tenant-1"), alpha)
        with self.assertRaises(DuplicateAssignmentError):
            store.save_assignment(alpha)
        store.save_assignment(assignment("alice", "editor", "tenant-1", expires_at=T0 + timedelta(days=1)), overwrite=True)
        self.assertIsNotNone(store.get_assignment(subject_id="alice", role_id="editor", tenant_id="tenant-1").expires_at)
        removed = store.delete_assignment(subject_id="alice", role_id="editor", tenant_id="tenant-1")
        self.assertIsNotNone(removed)
        self.assertIsNone(store.delete_assignment(subject_id="alice", role_id="editor", tenant_id="tenant-1"))

    def test_store_replace_roles_and_assignments(self) -> None:
        store = InMemoryRbacStore()
        store.save_role(role("old"))
        store.replace_roles([role("new")])
        self.assertIsNone(store.get_role("old"))
        self.assertIsNotNone(store.get_role("new"))
        store.save_assignment(assignment())
        store.replace_assignments([assignment("bob", "new", "tenant-2")])
        self.assertEqual(len(store.list_assignments()), 1)
        self.assertEqual(store.list_assignments()[0].subject_id, "bob")


if __name__ == "__main__":
    unittest.main()

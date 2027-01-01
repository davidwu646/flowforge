"""Standard-library tests for immutable RBAC models and value objects."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from types import MappingProxyType

from flowforge.rbac import (
    AccessDecision,
    AccessRequest,
    InvalidPermissionError,
    Permission,
    PolicyEffect,
    RbacValidationError,
    Role,
    RoleAssignment,
)

UTC = timezone.utc
T0 = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)


class PermissionParsingTests(unittest.TestCase):
    def test_valid_standard_permissions(self) -> None:
        cases = [
            "workflow:read",
            "workflow:write",
            "workflow:delete",
            "run:execute",
            "workspace:read",
            "plugin:install",
            "audit_log:export",
            "custom-resource:do-something",
            "a:b",
            "resource_1:action_2",
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                permission = Permission.parse(raw)
                self.assertEqual(permission.value, raw)
                self.assertEqual(permission.resource, raw.split(":")[0])
                self.assertEqual(permission.action, raw.split(":")[1])
                self.assertEqual(str(permission), raw)
                self.assertFalse(permission.is_wildcard)

    def test_valid_wildcard_permissions(self) -> None:
        cases = [
            "workflow:*",
            "workflow:*:own",
            "*:read",
            "*:*",
            "run:*",
            "plugin:*",
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                permission = Permission(raw)
                self.assertTrue(permission.is_wildcard)

    def test_global_wildcard_metadata(self) -> None:
        permission = Permission("*:*")
        self.assertEqual(permission.resource, "*")
        self.assertEqual(permission.action, "*")
        self.assertEqual(permission.base, permission)
        self.assertTrue(permission.matches("workflow:delete"))

    def test_own_suffix_parsing(self) -> None:
        permission = Permission("workflow:read:own")
        self.assertTrue(permission.own_only)
        self.assertEqual(permission.resource, "workflow")
        self.assertEqual(permission.action, "read")
        self.assertEqual(permission.base, Permission("workflow:read"))
        self.assertEqual(Permission("workflow:read").base, Permission("workflow:read"))

    def test_wildcard_action_own_parsing(self) -> None:
        permission = Permission("workflow:*:own")
        self.assertTrue(permission.own_only)
        self.assertEqual(permission.base, Permission("workflow:*"))
        self.assertTrue(permission.is_wildcard)

    def test_global_wildcard_own_parsing(self) -> None:
        permission = Permission("*:*:own")
        self.assertTrue(permission.own_only)
        self.assertTrue(permission.is_wildcard)
        self.assertEqual(str(permission.base), "*:*")

    def test_rejects_non_string_values(self) -> None:
        for value in (None, 1, 1.5, True, [], {}, object()):
            with self.subTest(value=value):
                with self.assertRaises(InvalidPermissionError) as context:
                    Permission(value)  # type: ignore[arg-type]
                self.assertEqual(context.exception.reason, "not_a_string")
                self.assertEqual(context.exception.code, "INVALID_PERMISSION")

    def test_rejects_empty_permission(self) -> None:
        with self.assertRaises(InvalidPermissionError) as context:
            Permission("")
        self.assertEqual(context.exception.reason, "empty_permission")

    def test_rejects_surrounding_whitespace(self) -> None:
        for raw in (" workflow:read", "workflow:read ", " workflow:read "):
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidPermissionError) as context:
                    Permission(raw)
                self.assertEqual(context.exception.reason, "whitespace")

    def test_rejects_embedded_whitespace(self) -> None:
        for raw in ("work flow:read", "workflow:re ad", "workflow :read"):
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidPermissionError):
                    Permission(raw)

    def test_rejects_uppercase_segments(self) -> None:
        for raw in (
            "Workflow:read",
            "workflow:Read",
            "WORKFLOW:READ",
            "workflow:read:OWN",
            "*:Read",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidPermissionError) as context:
                    Permission(raw)
                self.assertIn(context.exception.reason, {"must_be_lowercase", "invalid_segment"})

    def test_rejects_empty_segments(self) -> None:
        for raw in (":read", "workflow:", "workflow::read", ":", "workflow:read:", "::"):
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidPermissionError) as context:
                    Permission(raw)
                self.assertEqual(context.exception.reason, "empty_segment")

    def test_rejects_wrong_segment_count(self) -> None:
        for raw in ("read", "workflow", "a:b:c:d", "workflow:read:own:extra"):
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidPermissionError) as context:
                    Permission(raw)
                self.assertIn(context.exception.reason, {"expected_resource_action", "unknown_permission_qualifier", "empty_segment"})

    def test_rejects_unknown_third_segment(self) -> None:
        for raw in ("workflow:read:all", "workflow:read:self", "workflow:read:public"):
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidPermissionError) as context:
                    Permission(raw)
                self.assertEqual(context.exception.reason, "unknown_permission_qualifier")

    def test_rejects_invalid_segment_characters(self) -> None:
        for raw in (
            "workflow.read:write",
            "workflow/read:write",
            "workflow@read:write",
            "1workflow:read",
            "_workflow:read",
            "-workflow:read",
            "workflow:1read",
            "workflow:read!",
            "workflow:read?",
            "workflow:\u00e9",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidPermissionError) as context:
                    Permission(raw)
                self.assertEqual(context.exception.reason, "invalid_segment")

    def test_rejects_partial_wildcards(self) -> None:
        for raw in ("work*:read", "workflow:re*", "*workflow:read", "workflow:read*"):
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidPermissionError):
                    Permission(raw)

    def test_rejects_overlong_permission(self) -> None:
        raw = "a:" + "b" * 130
        with self.assertRaises(InvalidPermissionError) as context:
            Permission(raw)
        self.assertEqual(context.exception.reason, "too_long")

    def test_rejects_control_characters(self) -> None:
        for raw in ("workflow:read\n", "workflow:\tread", "workflow:read\x00"):
            with self.subTest(raw=repr(raw)):
                with self.assertRaises(InvalidPermissionError):
                    Permission(raw)

    def test_error_has_structured_details(self) -> None:
        with self.assertRaises(InvalidPermissionError) as context:
            Permission("Workflow:read")
        error = context.exception
        self.assertEqual(error.permission, "Workflow:read")
        self.assertEqual(error.details["permission"], "Workflow:read")
        self.assertEqual(error.details["field"], "permission")
        self.assertEqual(error.to_dict()["code"], "INVALID_PERMISSION")

    def test_permission_is_hashable_and_immutable(self) -> None:
        first = Permission("workflow:read")
        second = Permission("workflow:read")
        self.assertEqual(first, second)
        self.assertEqual(hash(first), hash(second))
        self.assertEqual(len({first, second}), 1)
        with self.assertRaises(FrozenInstanceError):
            first.value = "workflow:write"  # type: ignore[misc]


class PermissionMatchingTests(unittest.TestCase):
    def test_exact_matches(self) -> None:
        permission = Permission("workflow:read")
        self.assertTrue(permission.matches("workflow:read"))
        self.assertTrue(permission.matches(Permission("workflow:read")))

    def test_exact_non_matches(self) -> None:
        permission = Permission("workflow:read")
        for requested in (
            "workflow:write",
            "run:read",
            "workspace:read",
            "workflow:delete",
        ):
            with self.subTest(requested=requested):
                self.assertFalse(permission.matches(requested))

    def test_resource_wildcard_matches_actions(self) -> None:
        permission = Permission("workflow:*")
        for requested in (
            "workflow:read",
            "workflow:write",
            "workflow:delete",
            "workflow:execute",
            "workflow:publish",
        ):
            with self.subTest(requested=requested):
                self.assertTrue(permission.matches(requested))

    def test_resource_wildcard_does_not_cross_resources(self) -> None:
        permission = Permission("workflow:*")
        for requested in ("run:read", "workspace:write", "workflow_run:read"):
            with self.subTest(requested=requested):
                self.assertFalse(permission.matches(requested))

    def test_action_wildcard_matches_resources(self) -> None:
        permission = Permission("*:read")
        for requested in (
            "workflow:read",
            "run:read",
            "workspace:read",
            "plugin:read",
        ):
            with self.subTest(requested=requested):
                self.assertTrue(permission.matches(requested))

    def test_action_wildcard_does_not_match_other_actions(self) -> None:
        permission = Permission("*:read")
        for requested in ("workflow:write", "workflow:delete", "workflow:execute"):
            with self.subTest(requested=requested):
                self.assertFalse(permission.matches(requested))

    def test_global_wildcard_matches_everything(self) -> None:
        permission = Permission("*:*")
        requested_permissions = [
            "workflow:read",
            "workflow:delete",
            "run:execute",
            "workspace:read",
            "*:write",
            "workflow:*",
            "workflow:read:own",
            "*:*",
        ]
        for requested in requested_permissions:
            with self.subTest(requested=requested):
                self.assertTrue(permission.matches(requested))

    def test_non_wildcard_does_not_match_request_wildcard(self) -> None:
        self.assertFalse(Permission("workflow:read").matches("workflow:*"))
        self.assertFalse(Permission("workflow:read").matches("*:*"))

    def test_resource_wildcard_covers_own_permission(self) -> None:
        self.assertTrue(Permission("workflow:*").matches("workflow:read:own"))
        self.assertTrue(Permission("workflow:write").matches("workflow:write:own"))

    def test_own_grant_does_not_cover_general_request(self) -> None:
        self.assertFalse(Permission("workflow:read:own").matches("workflow:read"))
        self.assertFalse(Permission("workflow:*:own").matches("workflow:read"))
        self.assertFalse(Permission("*:*:own").matches("workflow:read"))

    def test_own_grant_covers_own_request(self) -> None:
        self.assertTrue(Permission("workflow:read:own").matches("workflow:read:own"))
        self.assertTrue(Permission("workflow:*:own").matches("workflow:read:own"))
        self.assertTrue(Permission("*:*:own").matches("workflow:delete:own"))

    def test_own_grant_checks_resource_and_action(self) -> None:
        self.assertFalse(Permission("workflow:read:own").matches("workflow:write:own"))
        self.assertFalse(Permission("workflow:read:own").matches("run:read:own"))

    def test_wildcard_matrix(self) -> None:
        matrix = [
            ("workflow:read", "workflow:read", True),
            ("workflow:read", "workflow:write", False),
            ("workflow:read", "run:read", False),
            ("workflow:*", "workflow:read", True),
            ("workflow:*", "workflow:delete", True),
            ("workflow:*", "run:read", False),
            ("*:read", "workflow:read", True),
            ("*:read", "run:read", True),
            ("*:read", "workflow:write", False),
            ("*:*", "workflow:read", True),
            ("*:*", "workspace:delete", True),
            ("workflow:read:own", "workflow:read", False),
            ("workflow:read:own", "workflow:read:own", True),
            ("workflow:*", "workflow:read:own", True),
            ("workflow:*:own", "workflow:read", False),
            ("workflow:*:own", "workflow:write:own", True),
            ("*:*", "workflow:read:own", True),
            ("*:*:own", "workflow:read", False),
            ("*:*:own", "workflow:read:own", True),
        ]
        for grant, requested, expected in matrix:
            with self.subTest(grant=grant, requested=requested):
                self.assertIs(Permission(grant).matches(requested), expected)

    def test_matches_rejects_invalid_request(self) -> None:
        with self.assertRaises(InvalidPermissionError):
            Permission("*:*").matches("invalid")


class RoleModelTests(unittest.TestCase):
    def test_role_defaults_and_normalization(self) -> None:
        role = Role(
            id="reviewer",
            name="Reviewer",
            permissions=["workflow:read", "workflow:approve"],
            parent_role_ids=["viewer"],
        )
        self.assertEqual(role.id, "reviewer")
        self.assertEqual(role.name, "Reviewer")
        self.assertEqual(
            role.permissions,
            frozenset({Permission("workflow:read"), Permission("workflow:approve")}),
        )
        self.assertEqual(role.parent_role_ids, frozenset({"viewer"}))
        self.assertEqual(role.parent_ids, role.parent_role_ids)
        self.assertEqual(role.description, "")
        self.assertFalse(role.system)
        self.assertEqual(role.denied_permissions, frozenset())

    def test_role_normalizes_explicit_deny_sets(self) -> None:
        role = Role(
            id="limited",
            name="Limited",
            permissions={"workflow:*", "!workflow:delete", "run:read"},
            denied_permissions={"workflow:delete", "run:execute"},
        )
        self.assertEqual(
            role.permissions,
            frozenset({Permission("workflow:*"), Permission("run:read")}),
        )
        self.assertEqual(
            role.denied_permissions,
            frozenset({Permission("workflow:delete"), Permission("run:execute")}),
        )

    def test_role_accepts_permission_instances(self) -> None:
        role = Role(
            id="typed",
            name="Typed",
            permissions={Permission("workflow:read"), "!workflow:write"},
            denied_permissions={Permission("run:execute")},
        )
        self.assertEqual(role.permissions, frozenset({Permission("workflow:read")}))
        self.assertEqual(
            role.denied_permissions,
            frozenset({Permission("workflow:write"), Permission("run:execute")}),
        )

    def test_role_rejects_invalid_id(self) -> None:
        for value in ("", " bad", "bad id", "-bad", "a" * 65, "bad/id", 123, None):
            with self.subTest(value=value):
                with self.assertRaises(RbacValidationError):
                    Role(id=value, name="Name")  # type: ignore[arg-type]

    def test_role_rejects_invalid_name(self) -> None:
        for value in ("", "   ", "a" * 129, "bad\x00name", 123, None):
            with self.subTest(value=value):
                with self.assertRaises(RbacValidationError):
                    Role(id="valid", name=value)  # type: ignore[arg-type]

    def test_role_rejects_invalid_description(self) -> None:
        for value in ("a" * 1001, "bad\x00description", 123, None):
            with self.subTest(value=value):
                with self.assertRaises(RbacValidationError):
                    Role(id="valid", name="Valid", description=value)  # type: ignore[arg-type]

    def test_role_rejects_non_boolean_system_flag(self) -> None:
        for value in (1, 0, "true", None):
            with self.subTest(value=value):
                with self.assertRaises(RbacValidationError):
                    Role(id="valid", name="Valid", system=value)  # type: ignore[arg-type]

    def test_role_rejects_self_inheritance(self) -> None:
        with self.assertRaises(RbacValidationError) as context:
            Role(id="loop", name="Loop", parent_role_ids=["loop"])
        self.assertEqual(context.exception.reason, "self_inheritance")

    def test_role_rejects_string_permissions_container(self) -> None:
        with self.assertRaises(InvalidPermissionError):
            Role(id="bad", name="Bad", permissions="workflow:read")  # type: ignore[arg-type]

    def test_role_rejects_string_parent_container(self) -> None:
        with self.assertRaises(RbacValidationError):
            Role(id="bad", name="Bad", parent_role_ids="viewer")  # type: ignore[arg-type]

    def test_role_rejects_invalid_permission(self) -> None:
        with self.assertRaises(InvalidPermissionError):
            Role(id="bad", name="Bad", permissions=["Workflow:read"])

    def test_role_rejects_invalid_denied_permission(self) -> None:
        with self.assertRaises(InvalidPermissionError):
            Role(id="bad", name="Bad", denied_permissions=["workflow:bad:extra"])

    def test_role_rejects_invalid_parent_id(self) -> None:
        with self.assertRaises(RbacValidationError):
            Role(id="bad", name="Bad", parent_role_ids=["not valid"])

    def test_role_is_immutable_and_hashable(self) -> None:
        role = Role(id="immutable", name="Immutable", permissions=["workflow:read"])
        self.assertIsInstance(role.permissions, frozenset)
        self.assertEqual(hash(role), hash(Role(id="immutable", name="Immutable", permissions=["workflow:read"])))
        with self.assertRaises(FrozenInstanceError):
            role.name = "Changed"  # type: ignore[misc]

    def test_role_to_dict_is_deterministic(self) -> None:
        role = Role(
            id="deterministic",
            name="Deterministic",
            permissions={"workflow:write", "workflow:read"},
            denied_permissions={"workflow:delete"},
            parent_role_ids={"b", "a"},
            description="Stable",
            system=True,
        )
        self.assertEqual(
            role.to_dict(),
            {
                "id": "deterministic",
                "name": "Deterministic",
                "permissions": ["workflow:read", "workflow:write"],
                "denied_permissions": ["workflow:delete"],
                "parent_role_ids": ["a", "b"],
                "description": "Stable",
                "system": True,
            },
        )


class RoleAssignmentModelTests(unittest.TestCase):
    def test_assignment_defaults_and_utc_normalization(self) -> None:
        naive = datetime(2026, 12, 31, 12, 0)
        assignment = RoleAssignment(
            subject_id="alice",
            role_id="editor",
            tenant_id="tenant-1",
            granted_by="admin",
            granted_at=naive,
        )
        self.assertEqual(assignment.granted_at, T0)
        self.assertEqual(assignment.granted_at.tzinfo, UTC)
        self.assertIsNone(assignment.expires_at)
        self.assertIsNone(assignment.workspace_id)
        self.assertEqual(assignment.scope_key, ("tenant-1", "", "alice"))

    def test_assignment_expiry_boundary(self) -> None:
        expires = T0 + timedelta(minutes=5)
        assignment = RoleAssignment(
            subject_id="alice",
            role_id="editor",
            tenant_id="tenant-1",
            granted_by="admin",
            granted_at=T0,
            expires_at=expires,
        )
        self.assertTrue(assignment.is_active(T0))
        self.assertTrue(assignment.is_active(expires - timedelta(microseconds=1)))
        self.assertFalse(assignment.is_active(expires))
        self.assertFalse(assignment.is_active(expires + timedelta(seconds=1)))
        self.assertTrue(assignment.is_expired(expires))
        self.assertFalse(assignment.is_expired(expires - timedelta(microseconds=1)))

    def test_assignment_without_expiry_is_always_active(self) -> None:
        assignment = RoleAssignment("alice", "editor", "t1", "admin", T0)
        for now in (T0, T0 + timedelta(days=365), datetime(1970, 1, 1, tzinfo=UTC)):
            with self.subTest(now=now):
                self.assertTrue(assignment.is_active(now))
                self.assertFalse(assignment.is_expired(now))

    def test_assignment_expiry_allows_equal_granted_and_expiry(self) -> None:
        assignment = RoleAssignment(
            "alice",
            "editor",
            "t1",
            "admin",
            T0,
            expires_at=T0,
        )
        self.assertFalse(assignment.is_active(T0))

    def test_assignment_rejects_expiry_before_granted(self) -> None:
        with self.assertRaises(RbacValidationError) as context:
            RoleAssignment(
                "alice",
                "editor",
                "t1",
                "admin",
                T0,
                expires_at=T0 - timedelta(seconds=1),
            )
        self.assertEqual(context.exception.reason, "expires_before_granted")

    def test_assignment_rejects_invalid_identifiers(self) -> None:
        invalid_identifiers = ["", " bad", "bad id", "bad#id", "a" * 129, 123, None]
        for field in ("subject_id", "tenant_id", "granted_by"):
            for value in invalid_identifiers:
                with self.subTest(field=field, value=value):
                    kwargs = {
                        "subject_id": "alice",
                        "role_id": "editor",
                        "tenant_id": "tenant-1",
                        "granted_by": "admin",
                        "granted_at": T0,
                    }
                    kwargs[field] = value
                    with self.assertRaises(RbacValidationError):
                        RoleAssignment(**kwargs)  # type: ignore[arg-type]

    def test_assignment_rejects_invalid_workspace_and_role(self) -> None:
        with self.assertRaises(RbacValidationError):
            RoleAssignment("alice", "bad role", "t1", "admin", T0)
        with self.assertRaises(RbacValidationError):
            RoleAssignment("alice", "editor", "t1", "admin", T0, workspace_id="bad ws")

    def test_assignment_rejects_non_datetime_values(self) -> None:
        with self.assertRaises(RbacValidationError):
            RoleAssignment("alice", "editor", "t1", "admin", "2026-01-01")  # type: ignore[arg-type]
        with self.assertRaises(RbacValidationError):
            RoleAssignment(
                "alice",
                "editor",
                "t1",
                "admin",
                T0,
                expires_at="2026-01-02",  # type: ignore[arg-type]
            )

    def test_assignment_is_expired_rejects_naive_or_invalid_now(self) -> None:
        assignment = RoleAssignment("alice", "editor", "t1", "admin", T0)
        self.assertTrue(assignment.is_active(datetime(2026, 12, 31, 12, 0)))
        with self.assertRaises(RbacValidationError):
            assignment.is_active("now")  # type: ignore[arg-type]

    def test_assignment_scope_matching(self) -> None:
        tenant_wide = RoleAssignment("alice", "admin", "t1", "root", T0)
        workspace_only = RoleAssignment(
            "alice",
            "editor",
            "t1",
            "root",
            T0,
            workspace_id="ws-1",
        )
        self.assertTrue(tenant_wide.matches_scope("t1"))
        self.assertTrue(tenant_wide.matches_scope("t1", "ws-1"))
        self.assertFalse(tenant_wide.matches_scope("t2", "ws-1"))
        self.assertTrue(workspace_only.matches_scope("t1", "ws-1"))
        self.assertFalse(workspace_only.matches_scope("t1", "ws-2"))
        self.assertFalse(workspace_only.matches_scope("t1"))
        self.assertFalse(workspace_only.matches_scope("t2", "ws-1"))

    def test_assignment_is_immutable_and_to_dict(self) -> None:
        assignment = RoleAssignment(
            "alice",
            "editor",
            "t1",
            "admin",
            T0,
            expires_at=T0 + timedelta(hours=1),
            workspace_id="ws-1",
        )
        self.assertEqual(
            assignment.to_dict(),
            {
                "subject_id": "alice",
                "role_id": "editor",
                "tenant_id": "t1",
                "workspace_id": "ws-1",
                "granted_by": "admin",
                "granted_at": "2026-12-31T12:00:00+00:00",
                "expires_at": "2026-12-31T13:00:00+00:00",
            },
        )
        with self.assertRaises(FrozenInstanceError):
            assignment.role_id = "admin"  # type: ignore[misc]


class AccessRequestAndDecisionTests(unittest.TestCase):
    def test_request_defaults_and_aliases(self) -> None:
        request = AccessRequest(
            subject_id="alice",
            permission="workflow:read",
            tenant_id="t1",
        )
        self.assertEqual(request.subject, "alice")
        self.assertEqual(request.permission, Permission("workflow:read"))
        self.assertIsNone(request.resource_owner_id)
        self.assertEqual(request.context, {})
        self.assertIsNone(request.workspace_id)
        self.assertFalse(request.is_resource_owner)

    def test_request_owner_detection(self) -> None:
        owned = AccessRequest(
            subject_id="alice",
            permission="workflow:read:own",
            tenant_id="t1",
            resource_owner_id="alice",
        )
        other = AccessRequest(
            subject_id="alice",
            permission="workflow:read:own",
            tenant_id="t1",
            resource_owner_id="bob",
        )
        self.assertTrue(owned.is_resource_owner)
        self.assertFalse(other.is_resource_owner)

    def test_request_context_is_deeply_immutable(self) -> None:
        nested = {"roles": ["editor"], "meta": {"region": "eu"}}
        request = AccessRequest(
            subject_id="alice",
            permission="workflow:read",
            tenant_id="t1",
            context=nested,
        )
        nested["roles"].append("admin")
        nested["meta"]["region"] = "us"
        self.assertEqual(request.context["roles"], ("editor",))
        self.assertEqual(request.context["meta"]["region"], "eu")
        self.assertIsInstance(request.context, MappingProxyType)
        with self.assertRaises(TypeError):
            request.context["new"] = "value"  # type: ignore[index]
        self.assertEqual(request.context_value("missing", "fallback"), "fallback")

    def test_request_freezes_sets_and_preserves_primitives(self) -> None:
        request = AccessRequest(
            subject_id="alice",
            permission="workflow:read",
            tenant_id="t1",
            context={"scopes": {"a", "b"}, "count": 2, "flag": True, "none": None},
        )
        self.assertIsInstance(request.context["scopes"], frozenset)
        self.assertEqual(request.context["count"], 2)
        self.assertIs(request.context["flag"], True)
        self.assertIsNone(request.context["none"])

    def test_request_accepts_permission_instance(self) -> None:
        request = AccessRequest("alice", Permission("workflow:write"), "t1")
        self.assertEqual(request.permission.value, "workflow:write")

    def test_request_rejects_invalid_fields(self) -> None:
        invalid_identifiers = ["", " bad", "bad id", "bad#id", "a" * 129, 123]
        for field in ("subject_id", "tenant_id", "resource_owner_id", "workspace_id"):
            for value in invalid_identifiers:
                with self.subTest(field=field, value=value):
                    kwargs = {
                        "subject_id": "alice",
                        "permission": "workflow:read",
                        "tenant_id": "t1",
                    }
                    kwargs[field] = value
                    with self.assertRaises(RbacValidationError):
                        AccessRequest(**kwargs)  # type: ignore[arg-type]

    def test_request_rejects_invalid_permission(self) -> None:
        with self.assertRaises(InvalidPermissionError):
            AccessRequest("alice", "WORKFLOW:READ", "t1")

    def test_request_rejects_non_mapping_context(self) -> None:
        for value in (None, [], "context", 1):
            with self.subTest(value=value):
                with self.assertRaises(RbacValidationError):
                    AccessRequest("alice", "workflow:read", "t1", context=value)  # type: ignore[arg-type]

    def test_request_is_immutable(self) -> None:
        request = AccessRequest("alice", "workflow:read", "t1")
        with self.assertRaises(FrozenInstanceError):
            request.tenant_id = "t2"  # type: ignore[misc]

    def test_decision_valid_and_to_dict(self) -> None:
        decision = AccessDecision(
            allowed=True,
            matched_rules=["role 'editor' permission 'workflow:write'"],
            reason="allowed by editor",
            evaluated_at=T0,
        )
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.matched_rules, ("role 'editor' permission 'workflow:write'",))
        self.assertIsInstance(decision.matched_rules, tuple)
        self.assertEqual(
            decision.to_dict(),
            {
                "allowed": True,
                "matched_rules": ["role 'editor' permission 'workflow:write'"],
                "reason": "allowed by editor",
                "evaluated_at": "2026-12-31T12:00:00+00:00",
            },
        )

    def test_decision_normalizes_naive_evaluated_at(self) -> None:
        decision = AccessDecision(False, (), "denied", datetime(2026, 12, 31, 12, 0))
        self.assertEqual(decision.evaluated_at, T0)
        self.assertEqual(decision.evaluated_at.tzinfo, UTC)

    def test_decision_rejects_invalid_allowed(self) -> None:
        for value in (1, 0, "true", None):
            with self.subTest(value=value):
                with self.assertRaises(RbacValidationError):
                    AccessDecision(value, (), "reason", T0)  # type: ignore[arg-type]

    def test_decision_rejects_invalid_rules(self) -> None:
        for value in ("rule", [1], [None], 123, None):
            with self.subTest(value=value):
                with self.assertRaises(RbacValidationError):
                    AccessDecision(True, value, "reason", T0)  # type: ignore[arg-type]

    def test_decision_rejects_invalid_reason(self) -> None:
        for value in ("", "   ", "a" * 501, "bad\x00reason", 123, None):
            with self.subTest(value=value):
                with self.assertRaises(RbacValidationError):
                    AccessDecision(True, (), value, T0)  # type: ignore[arg-type]

    def test_decision_rejects_invalid_timestamp(self) -> None:
        with self.assertRaises(RbacValidationError):
            AccessDecision(True, (), "reason", "2026-01-01")  # type: ignore[arg-type]

    def test_decision_is_immutable(self) -> None:
        decision = AccessDecision(True, (), "allowed", T0)
        with self.assertRaises(FrozenInstanceError):
            decision.allowed = False  # type: ignore[misc]

    def test_policy_effect_values_and_string_coercion(self) -> None:
        self.assertEqual(PolicyEffect.ALLOW.value, "allow")
        self.assertEqual(PolicyEffect.DENY.value, "deny")
        self.assertEqual(PolicyEffect("allow"), PolicyEffect.ALLOW)
        self.assertEqual(PolicyEffect("deny"), PolicyEffect.DENY)
        with self.assertRaises(ValueError):
            PolicyEffect("maybe")

    def test_policy_effects_are_distinct(self) -> None:
        self.assertNotEqual(PolicyEffect.ALLOW, PolicyEffect.DENY)
        self.assertEqual({PolicyEffect.ALLOW, PolicyEffect.DENY}, set(PolicyEffect))


if __name__ == "__main__":
    unittest.main()

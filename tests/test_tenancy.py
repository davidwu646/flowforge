"""Standard-library tests for multi-tenant workspaces and repository isolation."""

from __future__ import annotations

import hashlib
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone

from flowforge import (
    AlreadyMemberError,
    CrossTenantAccessError,
    InMemoryAuditLog,
    InMemoryRunRepository,
    InMemoryTenancyStore,
    InMemoryWorkflowRepository,
    Invitation,
    InvitationAlreadyAcceptedError,
    InvitationExpiredError,
    InvitationNotFoundError,
    InvitationPrincipalMismatchError,
    InvitationRevokedError,
    InvitationStatus,
    IssuedInvitation,
    LastOwnerError,
    Membership,
    PendingInvitationError,
    Permission,
    PermissionDeniedError,
    RepositoryIsolationGuard,
    Role,
    RunRepository,
    RunStatus,
    TenancyService,
    TenancyValidationError,
    WorkflowDefinition,
    WorkflowRepository,
    WorkflowRun,
    Workspace,
    WorkspaceConflictError,
    WorkspaceNotFoundError,
    WorkspaceQuota,
    WorkspaceQuotaExceededError,
    WorkspaceSlugConflictError,
    hash_invitation_token,
    role_allows,
    role_permissions,
)

UTC = timezone.utc
T0 = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


class TenancyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.store = InMemoryTenancyStore()
        self.service = TenancyService(store=self.store, clock=self.clock)
        self.workflows = InMemoryWorkflowRepository()
        self.runs = InMemoryRunRepository()
        self.audit = InMemoryAuditLog()
        self.guard = RepositoryIsolationGuard(
            self.workflows,
            self.runs,
            audit_hook=self.audit,
            quota_provider=self.service.get_workspace_quota,
            clock=self.clock,
        )

    def add_member(self, workspace_id: str, inviter: str, principal: str, role: Role) -> Membership:
        issued = self.service.invite_member(inviter, workspace_id, principal, role)
        return self.service.accept_invitation(issued.token, principal)

    def wf_repo(self, principal: str, workspace_id: str):
        return self.service.workflow_repository(self.guard, principal, workspace_id)

    def run_repo(self, principal: str, workspace_id: str):
        return self.service.run_repository(self.guard, principal, workspace_id)

    def test_role_permission_matrix_and_membership_permissions(self) -> None:
        viewer = {
            Permission.WORKSPACE_READ,
            Permission.MEMBERS_READ,
            Permission.WORKFLOWS_READ,
            Permission.RUNS_READ,
        }
        editor = viewer | {
            Permission.WORKFLOWS_WRITE,
            Permission.RUNS_EXECUTE,
            Permission.RUNS_CANCEL,
        }
        admin = editor | {
            Permission.WORKSPACE_WRITE,
            Permission.MEMBERS_WRITE,
            Permission.WORKFLOWS_DELETE,
        }
        owner = admin | {Permission.WORKSPACE_DELETE}

        self.assertEqual(role_permissions(Role.VIEWER), frozenset(viewer))
        self.assertEqual(role_permissions("editor"), frozenset(editor))
        self.assertEqual(role_permissions(Role.ADMIN), frozenset(admin))
        self.assertEqual(role_permissions(Role.OWNER), frozenset(owner))
        self.assertEqual(owner, set(Permission))
        self.assertFalse(role_allows(Role.VIEWER, Permission.WORKFLOWS_WRITE))
        self.assertTrue(role_allows(Role.EDITOR, Permission.RUNS_EXECUTE))
        self.assertFalse(role_allows(Role.EDITOR, Permission.MEMBERS_WRITE))
        self.assertTrue(role_allows(Role.ADMIN, Permission.MEMBERS_WRITE))
        self.assertFalse(role_allows(Role.ADMIN, Permission.WORKSPACE_DELETE))

        membership = Membership(
            workspace_id="ws-1",
            principal_id="alice",
            role=Role.EDITOR,
            joined_at=T0,
        )
        self.assertTrue(membership.has_permission(Permission.WORKFLOWS_WRITE))
        self.assertFalse(membership.has_permission(Permission.WORKFLOWS_DELETE))
        with self.assertRaises(FrozenInstanceError):
            membership.role = Role.OWNER  # type: ignore[misc]
        with self.assertRaises(TenancyValidationError):
            Membership("ws-1", "alice", "superuser", T0)  # type: ignore[arg-type]

    def test_workspace_creation_derives_unique_slugs_and_lists_only_memberships(self) -> None:
        first = self.service.create_workspace("owner-1", "  Payments Ops  ")
        second = self.service.create_workspace("owner-2", "Payments Ops")
        self.assertEqual(first.slug, "payments-ops")
        self.assertEqual(second.slug, "payments-ops-2")
        self.assertEqual(first.name, "Payments Ops")
        self.assertEqual(self.service.get_workspace(first.workspace_id), first)
        with self.assertRaises(FrozenInstanceError):
            first.name = "mutated"  # type: ignore[misc]

        with self.assertRaises(WorkspaceSlugConflictError):
            self.service.create_workspace("owner-3", "Another", slug="payments-ops")
        with self.assertRaises(WorkspaceConflictError):
            self.service.create_workspace(
                "owner-2",
                "Duplicate",
                workspace_id=first.workspace_id,
            )

        issued = self.service.invite_member("owner-2", second.workspace_id, "owner-1", Role.VIEWER)
        self.service.accept_invitation(issued.token, "owner-1")
        self.assertEqual(
            [workspace.workspace_id for workspace in self.service.list_workspaces("owner-1")],
            sorted([first.workspace_id, second.workspace_id]),
        )
        self.assertEqual(self.service.list_workspaces("nobody"), [])

    def test_workspace_validation_and_quota_management_permissions(self) -> None:
        with self.assertRaises(TenancyValidationError):
            self.service.create_workspace("owner", "Valid", workspace_id="bad id")
        with self.assertRaises(TenancyValidationError):
            self.service.create_workspace("owner", "   ")
        with self.assertRaises(TenancyValidationError):
            WorkspaceQuota("ws-1", max_workflows=True)  # type: ignore[arg-type]
        with self.assertRaises(TenancyValidationError):
            WorkspaceQuota("ws-1", max_concurrent_runs=-1)

        workspace = self.service.create_workspace("owner", "Quota Lab")
        default = self.service.get_workspace_quota(workspace.workspace_id)
        self.assertEqual((default.max_workflows, default.max_concurrent_runs), (100, 10))
        updated = self.service.set_workspace_quota(
            "owner",
            workspace.workspace_id,
            max_workflows=2,
            max_concurrent_runs=1,
        )
        self.assertEqual(updated, self.service.get_workspace_quota(workspace.workspace_id))

        self.add_member(workspace.workspace_id, "owner", "admin", Role.ADMIN)
        self.add_member(workspace.workspace_id, "owner", "editor", Role.EDITOR)
        self.service.set_workspace_quota(
            "admin",
            workspace.workspace_id,
            max_workflows=3,
            max_concurrent_runs=2,
        )
        with self.assertRaises(PermissionDeniedError):
            self.service.set_workspace_quota(
                "editor",
                workspace.workspace_id,
                max_workflows=4,
                max_concurrent_runs=3,
            )
        with self.assertRaises(WorkspaceNotFoundError):
            self.service.get_workspace_quota("missing-ws")

    def test_invitation_token_hash_acceptance_and_single_use(self) -> None:
        workspace = self.service.create_workspace("owner", "Secure Invites")
        issued = self.service.invite_member(
            "owner",
            workspace.workspace_id,
            "alice",
            Role.EDITOR,
        )
        expected_hash = hashlib.sha256(issued.token.encode("utf-8")).hexdigest()
        self.assertEqual(issued.invitation.token_hash, expected_hash)
        self.assertEqual(hash_invitation_token(issued.token), expected_hash)
        self.assertNotIn(issued.token, repr(issued))
        self.assertNotIn(issued.token, repr(issued.invitation))
        self.assertEqual(
            self.store.get_invitation_by_token_hash(expected_hash),
            issued.invitation,
        )

        membership = self.service.accept_invitation(issued.token, "alice")
        self.assertEqual(membership.role, Role.EDITOR)
        self.assertTrue(membership.has_permission(Permission.WORKFLOWS_WRITE))
        self.assertEqual(len(self.service.list_members("owner", workspace.workspace_id)), 2)
        with self.assertRaises(InvitationAlreadyAcceptedError):
            self.service.accept_invitation(issued.token, "alice")

    def test_invalid_unknown_and_mismatched_invitations_fail_safely(self) -> None:
        workspace = self.service.create_workspace("owner", "Invite Safety")
        issued = self.service.invite_member(
            "owner",
            workspace.workspace_id,
            "alice",
            Role.VIEWER,
        )
        with self.assertRaises(InvitationPrincipalMismatchError):
            self.service.accept_invitation(issued.token, "bob")
        self.assertEqual(len(self.service.list_members("owner", workspace.workspace_id)), 1)

        with self.assertRaises(TenancyValidationError) as malformed:
            self.service.accept_invitation("too-short", "alice")
        self.assertNotIn("too-short", str(malformed.exception))

        unknown = "A" * 43
        with self.assertRaises(InvitationNotFoundError) as missing:
            self.service.accept_invitation(unknown, "alice")
        self.assertNotIn(unknown, str(missing.exception))
        self.assertNotIn(unknown, repr(dict(missing.exception.details)))

        membership = self.service.accept_invitation(issued.token, "alice")
        self.assertEqual(membership.principal_id, "alice")

    def test_invitation_expiry_boundary_and_reissue(self) -> None:
        workspace = self.service.create_workspace("owner", "Expiring Invites")
        issued = self.service.invite_member(
            "owner",
            workspace.workspace_id,
            "alice",
            Role.VIEWER,
            ttl=timedelta(seconds=60),
        )
        self.assertEqual(
            issued.invitation.status(T0 + timedelta(seconds=59)),
            InvitationStatus.PENDING,
        )
        self.clock.advance(seconds=60)
        self.assertTrue(issued.invitation.is_expired(self.clock.now))
        with self.assertRaises(InvitationExpiredError) as expired:
            self.service.accept_invitation(issued.token, "alice")
        self.assertEqual(expired.exception.invitation_id, issued.invitation.invitation_id)
        self.assertNotIn(issued.token, str(expired.exception))

        replacement = self.service.invite_member(
            "owner",
            workspace.workspace_id,
            "alice",
            Role.VIEWER,
            ttl=timedelta(seconds=60),
        )
        self.assertNotEqual(replacement.token, issued.token)
        self.assertEqual(
            self.service.accept_invitation(replacement.token, "alice").role,
            Role.VIEWER,
        )

    def test_invitation_revocation_duplicate_pending_and_member_checks(self) -> None:
        workspace = self.service.create_workspace("owner", "Revocation")
        first = self.service.invite_member(
            "owner",
            workspace.workspace_id,
            "alice",
            Role.EDITOR,
        )
        revoked = self.service.revoke_invitation(
            "owner",
            first.invitation.invitation_id,
        )
        self.assertEqual(revoked.status(self.clock.now), InvitationStatus.REVOKED)
        self.assertEqual(
            self.service.revoke_invitation("owner", first.invitation.invitation_id),
            revoked,
        )
        with self.assertRaises(InvitationRevokedError):
            self.service.accept_invitation(first.token, "alice")

        accepted = self.service.invite_member(
            "owner",
            workspace.workspace_id,
            "bob",
            Role.VIEWER,
        )
        self.service.accept_invitation(accepted.token, "bob")
        with self.assertRaises(InvitationAlreadyAcceptedError):
            self.service.revoke_invitation("owner", accepted.invitation.invitation_id)
        with self.assertRaises(AlreadyMemberError):
            self.service.invite_member(
                "owner",
                workspace.workspace_id,
                "bob",
                Role.VIEWER,
            )

        self.service.invite_member("owner", workspace.workspace_id, "carol", Role.VIEWER)
        with self.assertRaises(PendingInvitationError):
            self.service.invite_member("owner", workspace.workspace_id, "carol", Role.EDITOR)

    def test_role_assignment_authority_admin_vs_owner(self) -> None:
        workspace = self.service.create_workspace("owner", "Role Authority")
        self.add_member(workspace.workspace_id, "owner", "admin", Role.ADMIN)
        self.add_member(workspace.workspace_id, "owner", "carol", Role.EDITOR)

        allowed = self.service.invite_member(
            "admin",
            workspace.workspace_id,
            "dave",
            Role.VIEWER,
        )
        self.service.accept_invitation(allowed.token, "dave")
        with self.assertRaises(PermissionDeniedError) as admin_role:
            self.service.invite_member(
                "admin",
                workspace.workspace_id,
                "eve",
                Role.ADMIN,
            )
        self.assertEqual(admin_role.exception.reason, "role_authority")
        with self.assertRaises(PermissionDeniedError):
            self.service.invite_member(
                "admin",
                workspace.workspace_id,
                "evil",
                Role.OWNER,
            )
        with self.assertRaises(PermissionDeniedError):
            self.service.change_member_role(
                "admin",
                workspace.workspace_id,
                "owner",
                Role.VIEWER,
            )
        promoted = self.service.change_member_role(
            "owner",
            workspace.workspace_id,
            "carol",
            Role.ADMIN,
        )
        self.assertEqual(promoted.role, Role.ADMIN)
        with self.assertRaises(PermissionDeniedError):
            self.service.change_member_role(
                "dave",
                workspace.workspace_id,
                "carol",
                Role.VIEWER,
            )

    def test_last_owner_protection_and_owner_transition(self) -> None:
        workspace = self.service.create_workspace("owner", "Owner Safety")
        with self.assertRaises(LastOwnerError):
            self.service.change_member_role(
                "owner",
                workspace.workspace_id,
                "owner",
                Role.VIEWER,
            )
        with self.assertRaises(LastOwnerError):
            self.service.remove_member("owner", workspace.workspace_id, "owner")

        self.add_member(workspace.workspace_id, "owner", "bob", Role.OWNER)
        demoted = self.service.change_member_role(
            "owner",
            workspace.workspace_id,
            "owner",
            Role.ADMIN,
        )
        self.assertEqual(demoted.role, Role.ADMIN)
        with self.assertRaises(LastOwnerError):
            self.service.remove_member("bob", workspace.workspace_id, "bob")
        with self.assertRaises(PermissionDeniedError):
            self.service.remove_member("owner", workspace.workspace_id, "bob")
        self.assertTrue(self.service.remove_member("bob", workspace.workspace_id, "owner"))
        self.assertFalse(self.service.remove_member("bob", workspace.workspace_id, "owner"))

    def test_guarded_repository_permission_enforcement_by_role(self) -> None:
        workspace = self.service.create_workspace("owner", "Role Guard")
        ws_id = workspace.workspace_id
        self.add_member(ws_id, "owner", "viewer", Role.VIEWER)
        self.add_member(ws_id, "owner", "editor", Role.EDITOR)
        self.add_member(ws_id, "owner", "admin", Role.ADMIN)
        self.wf_repo("owner", ws_id).save(WorkflowDefinition(id="wf-base", name="Base"))

        viewer_repo = self.wf_repo("viewer", ws_id)
        self.assertEqual(viewer_repo.get("wf-base"), WorkflowDefinition(id="wf-base", name="Base"))
        with self.assertRaises(PermissionDeniedError):
            viewer_repo.save(WorkflowDefinition(id="wf-viewer"))

        editor_repo = self.wf_repo("editor", ws_id)
        editor_repo.save(WorkflowDefinition(id="wf-editor"))
        with self.assertRaises(PermissionDeniedError):
            editor_repo.delete("wf-editor")

        self.assertTrue(self.wf_repo("admin", ws_id).delete("wf-editor"))
        with self.assertRaises(PermissionDeniedError):
            self.run_repo("viewer", ws_id).save(
                WorkflowRun(run_id="run-viewer", workflow_id="wf-base")
            )
        self.assertEqual(
            self.run_repo("editor", ws_id).save(
                WorkflowRun(run_id="run-editor", workflow_id="wf-base")
            ),
            1,
        )
        self.assertIsNotNone(self.run_repo("viewer", ws_id).get("run-editor"))

    def test_cross_tenant_workflow_isolation_and_audit_hook(self) -> None:
        ws_a = self.service.create_workspace("owner-a", "Tenant A")
        ws_b = self.service.create_workspace("owner-b", "Tenant B")
        repo_a = self.wf_repo("owner-a", ws_a.workspace_id)
        repo_b = self.wf_repo("owner-b", ws_b.workspace_id)
        repo_a.save(WorkflowDefinition(id="wf-a", name="Secret A"))
        repo_b.save(WorkflowDefinition(id="wf-b", name="Tenant B"))

        with self.assertRaises(CrossTenantAccessError):
            repo_b.get("wf-a")
        with self.assertRaises(CrossTenantAccessError):
            repo_b.get_version("wf-a")
        with self.assertRaises(CrossTenantAccessError):
            repo_b.save(WorkflowDefinition(id="wf-a", name="Overwrite"))

        self.assertEqual(repo_a.get("wf-a").name, "Secret A")
        self.assertEqual([item.id for item in repo_b.list()], ["wf-b"])
        self.assertEqual(repo_b.count(), 1)

        self.workflows.save(WorkflowDefinition(id="wf-raw"))
        with self.assertRaises(CrossTenantAccessError):
            repo_a.get("wf-raw")

        denied = self.audit.list(outcome="denied", action="tenancy.cross_tenant_access")
        self.assertGreaterEqual(len(denied), 4)
        for event in denied:
            expected_workspace = (
                ws_b.workspace_id if event.resource_id == "wf-a" else ws_a.workspace_id
            )
            self.assertEqual(event.metadata["workspace_id"], expected_workspace)
            self.assertEqual(event.metadata["reason"], "cross_tenant_access")

    def test_cross_tenant_run_isolation_workflow_binding_and_filters(self) -> None:
        ws_a = self.service.create_workspace("owner-a", "Runs A")
        ws_b = self.service.create_workspace("owner-b", "Runs B")
        repo_a = self.wf_repo("owner-a", ws_a.workspace_id)
        repo_b = self.wf_repo("owner-b", ws_b.workspace_id)
        repo_a.save(WorkflowDefinition(id="wf-a"))
        repo_b.save(WorkflowDefinition(id="wf-b"))
        runs_a = self.run_repo("owner-a", ws_a.workspace_id)
        runs_b = self.run_repo("owner-b", ws_b.workspace_id)
        runs_a.save(WorkflowRun(run_id="run-a", workflow_id="wf-a", status=RunStatus.RUNNING))
        runs_a.save(WorkflowRun(run_id="run-a-done", workflow_id="wf-a", status=RunStatus.SUCCEEDED))

        with self.assertRaises(CrossTenantAccessError):
            runs_b.get("run-a")
        with self.assertRaises(CrossTenantAccessError):
            runs_b.save(WorkflowRun(run_id="run-evil", workflow_id="wf-a"))
        runs_b.save(WorkflowRun(run_id="run-b", workflow_id="wf-b", status=RunStatus.PENDING))

        self.assertEqual([run.run_id for run in runs_b.list()], ["run-b"])
        self.assertEqual(runs_b.count(), 1)
        self.assertEqual(runs_b.count(status=RunStatus.RUNNING), 0)
        self.assertEqual(
            [run.run_id for run in runs_a.list(workflow_id="wf-a", status=RunStatus.SUCCEEDED)],
            ["run-a-done"],
        )
        self.assertGreaterEqual(len(self.audit.list(outcome="denied")), 2)

    def test_workflow_quota_blocks_new_but_allows_updates_and_delete(self) -> None:
        workspace = self.service.create_workspace("owner", "Workflow Quota")
        ws_id = workspace.workspace_id
        self.service.set_workspace_quota(
            "owner",
            ws_id,
            max_workflows=1,
            max_concurrent_runs=10,
        )
        repo = self.wf_repo("owner", ws_id)
        self.assertEqual(repo.save(WorkflowDefinition(id="wf-1")), 1)
        with self.assertRaises(WorkspaceQuotaExceededError) as exceeded:
            repo.save(WorkflowDefinition(id="wf-2"))
        self.assertEqual(exceeded.exception.resource, "workflows")
        self.assertEqual((exceeded.exception.limit, exceeded.exception.current), (1, 1))

        self.assertEqual(repo.save(WorkflowDefinition(id="wf-1", name="Updated")), 2)
        self.assertTrue(repo.delete("wf-1"))
        self.assertEqual(repo.save(WorkflowDefinition(id="wf-2")), 1)
        quota_events = self.audit.list(action="tenancy.quota_denied", outcome="denied")
        self.assertEqual(len(quota_events), 1)

    def test_concurrent_run_quota_counts_active_runs_and_allows_transitions(self) -> None:
        workspace = self.service.create_workspace("owner", "Run Quota")
        ws_id = workspace.workspace_id
        self.service.set_workspace_quota(
            "owner",
            ws_id,
            max_workflows=10,
            max_concurrent_runs=2,
        )
        wf_repo = self.wf_repo("owner", ws_id)
        repo = self.run_repo("owner", ws_id)
        wf_repo.save(WorkflowDefinition(id="wf-1"))
        self.assertEqual(
            repo.save(WorkflowRun(run_id="run-1", workflow_id="wf-1", status=RunStatus.RUNNING)),
            1,
        )
        self.assertEqual(
            repo.save(WorkflowRun(run_id="run-2", workflow_id="wf-1", status=RunStatus.PENDING)),
            1,
        )
        with self.assertRaises(WorkspaceQuotaExceededError) as exceeded:
            repo.save(WorkflowRun(run_id="run-3", workflow_id="wf-1", status=RunStatus.RUNNING))
        self.assertEqual(exceeded.exception.resource, "concurrent_runs")
        self.assertEqual((exceeded.exception.limit, exceeded.exception.current), (2, 2))

        self.assertEqual(
            repo.save(
                WorkflowRun(run_id="run-2", workflow_id="wf-1", status=RunStatus.RUNNING),
                expected_version=1,
            ),
            2,
        )
        self.assertEqual(
            repo.save(WorkflowRun(run_id="run-done", workflow_id="wf-1", status=RunStatus.SUCCEEDED)),
            1,
        )
        self.assertEqual(
            repo.save(
                WorkflowRun(run_id="run-1", workflow_id="wf-1", status=RunStatus.SUCCEEDED),
                expected_version=1,
            ),
            2,
        )
        self.assertEqual(
            repo.save(WorkflowRun(run_id="run-3", workflow_id="wf-1", status=RunStatus.RUNNING)),
            1,
        )
        with self.assertRaises(WorkspaceQuotaExceededError):
            repo.save(WorkflowRun(run_id="run-4", workflow_id="wf-1", status=RunStatus.RUNNING))

    def test_concurrent_workflow_quota_is_atomic_under_threads(self) -> None:
        workspace = self.service.create_workspace("owner-a", "Concurrent Quota")
        ws_id = workspace.workspace_id
        self.service.set_workspace_quota(
            "owner-a",
            ws_id,
            max_workflows=1,
            max_concurrent_runs=5,
        )

        def save_one(index: int) -> object:
            try:
                self.wf_repo("owner-a", ws_id).save(WorkflowDefinition(id=f"wf-{index}"))
                return True
            except Exception as exc:
                return exc

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(save_one, range(8)))
        self.assertEqual(sum(1 for result in results if result is True), 1)
        self.assertEqual(
            sum(1 for result in results if isinstance(result, WorkspaceQuotaExceededError)),
            7,
        )
        self.assertEqual(self.wf_repo("owner-a", ws_id).count(), 1)
        self.assertEqual(self.workflows.count(), 1)

    def test_guarded_repositories_implement_protocols_and_apply_pagination(self) -> None:
        ws_a = self.service.create_workspace("owner-a", "Protocol A")
        ws_b = self.service.create_workspace("owner-b", "Protocol B")
        repo_a = self.wf_repo("owner-a", ws_a.workspace_id)
        repo_b = self.wf_repo("owner-b", ws_b.workspace_id)
        self.assertIsInstance(repo_a, WorkflowRepository)
        self.assertIsInstance(self.run_repo("owner-a", ws_a.workspace_id), RunRepository)

        for workflow_id in ("wf-a1", "wf-a2", "wf-a3"):
            repo_a.save(WorkflowDefinition(id=workflow_id))
        repo_b.save(WorkflowDefinition(id="wf-b1"))
        self.assertEqual([item.id for item in repo_a.list(limit=2, offset=0)], ["wf-a1", "wf-a2"])
        self.assertEqual([item.id for item in repo_a.list(limit=2, offset=2)], ["wf-a3"])
        self.assertEqual(repo_a.count(), 3)
        self.assertEqual(repo_b.count(), 1)
        self.assertEqual(self.workflows.count(), 4)
        with self.assertRaises(TenancyValidationError):
            repo_a.list(limit=0)

    def test_store_rejects_token_hash_mutation_and_models_validate_inputs(self) -> None:
        workspace = self.service.create_workspace("owner", "Invariants")
        issued = self.service.invite_member(
            "owner",
            workspace.workspace_id,
            "alice",
            Role.VIEWER,
        )
        mutated = replace(issued.invitation, token_hash="a" * 64)
        with self.assertRaises(TenancyValidationError):
            self.store.save_invitation(mutated)
        with self.assertRaises(TenancyValidationError):
            Invitation(
                invitation_id="inv-bad",
                workspace_id=workspace.workspace_id,
                invitee_id="bob",
                role=Role.VIEWER,
                token_hash="a" * 64,
                invited_by="owner",
                created_at=T0,
                expires_at=T0,
            )
        with self.assertRaises(TenancyValidationError):
            IssuedInvitation(invitation=issued.invitation, token="B" * 43)
        with self.assertRaises(TenancyValidationError):
            Workspace("ws-1", "Name", "Bad Slug", "owner")
        with self.assertRaises(TenancyValidationError):
            Membership("ws-1", "bad principal", Role.VIEWER)

    def test_revocation_requires_member_write_and_role_authority(self) -> None:
        workspace = self.service.create_workspace("owner", "Revoke Authority")
        ws_id = workspace.workspace_id
        self.add_member(ws_id, "owner", "admin", Role.ADMIN)
        self.add_member(ws_id, "owner", "editor", Role.EDITOR)

        viewer_invite = self.service.invite_member("admin", ws_id, "dave", Role.VIEWER)
        revoked = self.service.revoke_invitation("admin", viewer_invite.invitation.invitation_id)
        self.assertEqual(revoked.status(self.clock.now), InvitationStatus.REVOKED)

        owner_invite = self.service.invite_member("owner", ws_id, "new-owner", Role.OWNER)
        with self.assertRaises(PermissionDeniedError):
            self.service.revoke_invitation("admin", owner_invite.invitation.invitation_id)
        with self.assertRaises(PermissionDeniedError):
            self.service.invite_member("editor", ws_id, "eve", Role.VIEWER)


if __name__ == "__main__":
    unittest.main()

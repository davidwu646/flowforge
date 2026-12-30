"""Thread-safe in-memory approval service with audit hooks and inbox queries."""

from __future__ import annotations

import hashlib
import inspect
import json
import statistics
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timezone
from threading import RLock
from typing import TYPE_CHECKING, Any, Protocol

from .errors import (
    ApprovalAuthorizationError,
    ApprovalConflictError,
    ApprovalIdempotencyConflictError,
    ApprovalNotFoundError,
    ApprovalStateError,
    ApprovalValidationError,
    ApprovalVersionConflictError,
    DuplicateDecisionError,
)
from .models import (
    ApprovalAuditEvent,
    ApprovalPage,
    ApprovalPolicy,
    ApprovalPolicyKind,
    ApprovalRequest,
    ApprovalState,
    ApprovalStats,
    AuditEventType,
    Decision,
    EscalationRecord,
    ReminderRecord,
    Verdict,
    ensure_utc,
    thaw_payload_summary,
    validate_identifier,
)

if TYPE_CHECKING:
    from .escalation import EscalationAction

MAX_PAGE_SIZE = 1_000
DEFAULT_PAGE_SIZE = 100
MAX_CHANGE_REASON_LENGTH = 1_000


class ClockLike(Protocol):
    """Protocol for clocks exposing a ``now`` method."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC timestamp."""


ApprovalClock = Callable[[], datetime] | ClockLike
PairMembershipResolver = Callable[[str, str], bool]
SingleMembershipResolver = Callable[[str], Iterable[str]]
MembershipResolver = PairMembershipResolver | SingleMembershipResolver
AuditListener = Callable[[ApprovalAuditEvent], None]
AdminResolver = Callable[[str], bool]


class DelegationResolverProtocol(Protocol):
    """Structural interface used by the service for effective approver lookup."""

    def resolve_approvers(
        self,
        approvers: Iterable[str],
        *,
        now: datetime,
        tenant_id: str | None,
        workflow_id: str | None,
    ) -> Iterable[str]:
        """Resolve original approver identifiers to effective approvers."""


def _coerce_state_for_filter(value: object) -> ApprovalState:
    if isinstance(value, ApprovalState):
        return value
    if isinstance(value, str):
        try:
            return ApprovalState(value.strip().lower())
        except ValueError as exc:
            raise ApprovalValidationError(
                "state filter is not a supported approval state",
                details={"allowed": tuple(state.value for state in ApprovalState)},
            ) from exc
    raise ApprovalValidationError(
        "state filter values must be ApprovalState or strings",
        details={"value_type": type(value).__name__},
    )


def _normalize_state_filter(
    state: ApprovalState | str | Iterable[ApprovalState | str] | None,
) -> frozenset[ApprovalState] | None:
    if state is None:
        return None
    if isinstance(state, (ApprovalState, str)):
        return frozenset({_coerce_state_for_filter(state)})
    if isinstance(state, (bytes, bytearray)) or not isinstance(state, Iterable):
        raise ApprovalValidationError("state filter must be a state or iterable of states")
    states = frozenset(_coerce_state_for_filter(item) for item in state)
    if not states:
        raise ApprovalValidationError("state filter must not be empty")
    return states


def _normalize_pagination(
    *,
    offset: int,
    limit: int,
    page: int | None,
    page_size: int | None,
) -> tuple[int, int]:
    for field_name, value in (("offset", offset), ("limit", limit)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ApprovalValidationError(f"{field_name} must be an integer")
    if offset < 0:
        raise ApprovalValidationError("offset must be non-negative")
    if limit < 1 or limit > MAX_PAGE_SIZE:
        raise ApprovalValidationError(
            f"limit must be between 1 and {MAX_PAGE_SIZE}",
            details={"max_page_size": MAX_PAGE_SIZE},
        )
    if page is None and page_size is None:
        return offset, limit
    if page is None:
        page = 1
    if page_size is None:
        page_size = limit
    for field_name, value in (("page", page), ("page_size", page_size)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ApprovalValidationError(f"{field_name} must be an integer")
    if page < 1:
        raise ApprovalValidationError("page must be at least 1")
    if page_size < 1 or page_size > MAX_PAGE_SIZE:
        raise ApprovalValidationError(
            f"page_size must be between 1 and {MAX_PAGE_SIZE}",
            details={"max_page_size": MAX_PAGE_SIZE},
        )
    if offset != 0:
        raise ApprovalValidationError("offset cannot be combined with page")
    return (page - 1) * page_size, page_size


def _request_fingerprint(request: ApprovalRequest) -> str:
    document = {
        "run_id": request.run_id,
        "workflow_id": request.workflow_id,
        "node_id": request.node_id,
        "tenant_id": request.tenant_id,
        "title": request.title,
        "description": request.description,
        "payload_summary": thaw_payload_summary(request.payload_summary),
        "requester": request.requester,
        "approver_users": list(request.approver_users),
        "approver_groups": list(request.approver_groups),
        "policy": request.policy.to_dict(),
        "expires_at": request.expires_at.isoformat(),
        "separation_of_duties": request.separation_of_duties,
    }
    encoded = json.dumps(
        document,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _detect_membership_arity(resolver: MembershipResolver | None) -> int:
    if resolver is None:
        return 0
    try:
        signature = inspect.signature(resolver)
    except (TypeError, ValueError):
        return 2
    positional = [
        parameter
        for parameter in signature.parameters.values()
        if parameter.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if any(
        parameter.kind is inspect.Parameter.VAR_POSITIONAL
        for parameter in signature.parameters.values()
    ):
        return 2
    if len(positional) == 1:
        return 1
    return 2


class ApprovalService:
    """Thread-safe in-memory human approval workflow service.

    All stored models are immutable snapshots. Mutations are performed under a
    re-entrant lock, optimistic ``version`` checks are supported, and audit
    listeners are invoked outside the lock with per-listener exception
    isolation. Supplying no membership resolver denies group authorization by
    default; supplying no audit hook records nothing externally.
    """

    def __init__(
        self,
        *,
        clock: ApprovalClock | None = None,
        membership_resolver: MembershipResolver | None = None,
        audit_hook: AuditListener | None = None,
        audit_hooks: Iterable[AuditListener] | AuditListener | None = None,
        allow_change_of_mind: bool = False,
        admin_users: Iterable[str] = (),
        admin_resolver: AdminResolver | None = None,
        delegation_resolver: DelegationResolverProtocol | None = None,
    ) -> None:
        if clock is not None and not callable(clock) and not callable(getattr(clock, "now", None)):
            raise TypeError("clock must be callable or expose a callable now() method")
        if membership_resolver is not None and not callable(membership_resolver):
            raise TypeError("membership_resolver must be callable or None")
        if audit_hook is not None and not callable(audit_hook):
            raise TypeError("audit_hook must be callable or None")
        if admin_resolver is not None and not callable(admin_resolver):
            raise TypeError("admin_resolver must be callable or None")
        if delegation_resolver is not None and not callable(
            getattr(delegation_resolver, "resolve_approvers", None)
        ):
            raise TypeError("delegation_resolver must expose resolve_approvers()")
        if not isinstance(allow_change_of_mind, bool):
            raise TypeError("allow_change_of_mind must be a boolean")
        if isinstance(admin_users, (str, bytes, bytearray)) or not isinstance(admin_users, Iterable):
            raise TypeError("admin_users must be an iterable of identifiers")

        self._clock: ApprovalClock = clock if clock is not None else ensure_utc_clock
        self._membership_resolver = membership_resolver
        self._membership_arity = _detect_membership_arity(membership_resolver)
        self._allow_change_of_mind = allow_change_of_mind
        self._admin_users = frozenset(
            validate_identifier(item, field_name="admin_users") for item in admin_users
        )
        self._admin_resolver = admin_resolver
        self._delegation_resolver = delegation_resolver
        self._audit_listeners: list[AuditListener] = []
        self._lock = RLock()
        self._requests: dict[str, ApprovalRequest] = {}
        self._idempotency: dict[str, tuple[str, str]] = {}

        if audit_hook is not None:
            self._audit_listeners.append(audit_hook)
        if audit_hooks is not None:
            if callable(audit_hooks):
                hooks: Iterable[AuditListener] = (audit_hooks,)
            elif isinstance(audit_hooks, (str, bytes, bytearray)) or not isinstance(
                audit_hooks, Iterable
            ):
                raise TypeError("audit_hooks must be an iterable of callables")
            else:
                hooks = audit_hooks
            for hook in hooks:
                if not callable(hook):
                    raise TypeError("audit_hooks must contain only callables")
                if hook not in self._audit_listeners:
                    self._audit_listeners.append(hook)

    def __len__(self) -> int:
        """Return the number of stored approval requests."""

        with self._lock:
            return len(self._requests)

    def _now(self, explicit: datetime | None = None) -> datetime:
        if explicit is not None:
            return ensure_utc(explicit, field_name="now")
        clock = self._clock
        raw = clock() if callable(clock) else clock.now()
        return ensure_utc(raw, field_name="clock")

    def current_time(self) -> datetime:
        """Return the service's current normalized UTC time."""

        return self._now()

    def create(
        self,
        request: ApprovalRequest | None = None,
        *,
        request_id: str | None = None,
        run_id: str | None = None,
        workflow_id: str | None = None,
        node_id: str | None = None,
        tenant_id: str | None = None,
        title: str | None = None,
        description: str = "",
        payload_summary: Mapping[str, Any] | None = None,
        requester: str | None = None,
        approver_users: Iterable[str] = (),
        approver_groups: Iterable[str] = (),
        policy: (
            ApprovalPolicy
            | ApprovalPolicyKind
            | str
            | Mapping[str, Any]
            | tuple[object, object]
            | None
        ) = None,
        created_at: datetime | None = None,
        expires_at: datetime | None = None,
        separation_of_duties: bool = True,
        idempotency_key: str | None = None,
    ) -> ApprovalRequest:
        """Create an approval request, idempotently when a key is supplied.

        Reusing an idempotency key with the same logical request returns the
        original immutable request without emitting a second created event.
        Reusing the key with different data raises
        :class:`ApprovalIdempotencyConflictError`.
        """

        operation_time = self._now()
        if request is not None:
            if not isinstance(request, ApprovalRequest):
                raise ApprovalValidationError("request must be an ApprovalRequest")
            has_individual_fields = any(
                value is not None
                for value in (
                    request_id,
                    run_id,
                    workflow_id,
                    node_id,
                    tenant_id,
                    title,
                    payload_summary,
                    requester,
                    expires_at,
                )
            ) or bool(approver_users) or bool(approver_groups) or policy is not None
            if has_individual_fields:
                raise ApprovalValidationError(
                    "cannot combine an ApprovalRequest object with individual create fields"
                )
            candidate = request
            if idempotency_key is not None:
                if request.idempotency_key not in (None, idempotency_key):
                    raise ApprovalValidationError(
                        "idempotency_key conflicts with the supplied ApprovalRequest"
                    )
                candidate = replace(request, idempotency_key=idempotency_key)
        else:
            if expires_at is None:
                raise ApprovalValidationError(
                    "expires_at is required",
                    details={"field": "expires_at"},
                )
            if isinstance(approver_users, (str, bytes, bytearray)) or not isinstance(
                approver_users, Iterable
            ):
                raise ApprovalValidationError("approver_users must be an iterable of identifiers")
            if isinstance(approver_groups, (str, bytes, bytearray)) or not isinstance(
                approver_groups, Iterable
            ):
                raise ApprovalValidationError("approver_groups must be an iterable of identifiers")
            candidate = ApprovalRequest(
                request_id=(
                    f"apr_{uuid.uuid4().hex}" if request_id is None else request_id
                ),
                run_id=run_id,  # type: ignore[arg-type]
                workflow_id=workflow_id,  # type: ignore[arg-type]
                node_id=node_id,  # type: ignore[arg-type]
                tenant_id=tenant_id,
                title=title,  # type: ignore[arg-type]
                description=description,
                payload_summary={} if payload_summary is None else payload_summary,
                requester=requester,  # type: ignore[arg-type]
                approver_users=tuple(approver_users),
                approver_groups=tuple(approver_groups),
                policy=ApprovalPolicy.any_one() if policy is None else policy,  # type: ignore[arg-type]
                created_at=self._now(created_at),
                expires_at=expires_at,
                separation_of_duties=separation_of_duties,
                idempotency_key=idempotency_key,
            )

        if candidate.state is not ApprovalState.PENDING or candidate.decisions:
            raise ApprovalValidationError(
                "new approval requests must be pending and have no decisions",
                details={"field": "state"},
            )

        fingerprint = _request_fingerprint(candidate)
        emitted = False
        with self._lock:
            key = candidate.idempotency_key
            if key is not None:
                entry = self._idempotency.get(key)
                if entry is not None:
                    existing_fingerprint, existing_request_id = entry
                    if existing_fingerprint != fingerprint:
                        raise ApprovalIdempotencyConflictError(key)
                    return self._requests[existing_request_id]
            if candidate.request_id in self._requests:
                raise ApprovalConflictError(
                    f"Approval request {candidate.request_id!r} already exists",
                    details={"request_id": candidate.request_id},
                )
            self._requests[candidate.request_id] = candidate
            if key is not None:
                self._idempotency[key] = (fingerprint, candidate.request_id)
            emitted = True

        if emitted:
            event = ApprovalAuditEvent(
                event_type=AuditEventType.CREATED,
                request_id=candidate.request_id,
                occurred_at=operation_time,
                state=candidate.state,
                version=candidate.version,
                actor=candidate.requester,
                details={
                    "run_id": candidate.run_id,
                    "workflow_id": candidate.workflow_id,
                    "node_id": candidate.node_id,
                    "tenant_id": candidate.tenant_id,
                    "policy": candidate.policy.label,
                },
            )
            self._emit(event)
        return candidate

    create_request = create

    def _group_membership(self, user_id: str, group_id: str) -> bool:
        resolver = self._membership_resolver
        if resolver is None:
            return False
        try:
            if self._membership_arity == 1:
                single_resolver: SingleMembershipResolver = resolver  # type: ignore[assignment]
                result = single_resolver(user_id)
                if isinstance(result, str):
                    return result == group_id
                return group_id in result
            pair_resolver: PairMembershipResolver = resolver  # type: ignore[assignment]
            return bool(pair_resolver(user_id, group_id))
        except Exception:
            return False

    def _effective_direct_approvers(
        self,
        request: ApprovalRequest,
        *,
        now: datetime,
    ) -> frozenset[str]:
        resolver = self._delegation_resolver
        if resolver is None or not request.approver_users:
            return frozenset(request.approver_users)
        try:
            resolved = resolver.resolve_approvers(
                request.approver_users,
                now=now,
                tenant_id=request.tenant_id,
                workflow_id=request.workflow_id,
            )
            return frozenset(resolved)
        except Exception:
            return frozenset(request.approver_users)

    def _is_authorized_locked(
        self,
        request: ApprovalRequest,
        user_id: str,
        *,
        now: datetime,
    ) -> bool:
        if user_id in self._effective_direct_approvers(request, now=now):
            return True
        return any(
            self._group_membership(user_id, group_id)
            for group_id in request.effective_groups
        )

    def _is_admin_locked(self, actor: str) -> bool:
        if actor in self._admin_users:
            return True
        if self._admin_resolver is None:
            return False
        try:
            return bool(self._admin_resolver(actor))
        except Exception:
            return False

    def decide(
        self,
        request_id: str,
        approver: str,
        verdict: Verdict | str,
        *,
        comment: str = "",
        channel: str = "api",
        decided_at: datetime | None = None,
        expected_version: int | None = None,
    ) -> ApprovalRequest:
        """Record an authorized approver decision and evaluate the policy.

        Repeating the same verdict is idempotent. Changing a prior verdict is
        controlled by ``allow_change_of_mind``. New or changed decisions after
        a terminal state are rejected.
        """

        validate_identifier(request_id, field_name="request_id")
        validate_identifier(approver, field_name="approver")
        if expected_version is not None and (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int)
            or expected_version < 1
        ):
            raise ApprovalValidationError("expected_version must be a positive integer")
        operation_time = self._now()
        decision_time = self._now(decided_at) if decided_at is not None else operation_time

        events: list[ApprovalAuditEvent] = []
        result: ApprovalRequest | None = None
        expired_request: ApprovalRequest | None = None
        expired_event: ApprovalAuditEvent | None = None

        with self._lock:
            request = self._requests.get(request_id)
            if request is None:
                raise ApprovalNotFoundError(request_id)
            if not self._is_authorized_locked(request, approver, now=operation_time):
                raise ApprovalAuthorizationError(
                    "Approver is not authorized for this request",
                    request_id=request_id,
                    actor=approver,
                )
            if expected_version is not None and expected_version != request.version:
                raise ApprovalVersionConflictError(
                    request_id,
                    expected_version=expected_version,
                    actual_version=request.version,
                )

            decision = Decision(
                approver=approver,
                verdict=verdict,
                decided_at=decision_time,
                comment=comment,
                channel=channel,
            )
            existing: Decision | None = None
            for previous in reversed(request.decisions):
                if previous.approver == approver:
                    existing = previous
                    break

            if request.is_terminal:
                if (
                    existing is not None
                    and existing.verdict is decision.verdict
                    and request.state in (ApprovalState.APPROVED, ApprovalState.REJECTED)
                ):
                    return request
                raise ApprovalStateError(
                    request_id,
                    state=request.state.value,
                    operation="decide",
                )

            if request.expires_at <= operation_time:
                expired_request = replace(
                    request,
                    state=ApprovalState.EXPIRED,
                    expired_at=request.expired_at or operation_time,
                    version=request.version + 1,
                )
                self._requests[request_id] = expired_request
                expired_event = ApprovalAuditEvent(
                    event_type=AuditEventType.EXPIRED,
                    request_id=request_id,
                    occurred_at=operation_time,
                    state=expired_request.state,
                    version=expired_request.version,
                    actor="system",
                    details={"reason": "decision_after_expiry"},
                )
            else:
                if existing is not None and existing.verdict is decision.verdict:
                    return request
                if existing is not None and not self._allow_change_of_mind:
                    raise DuplicateDecisionError(
                        request_id,
                        approver=approver,
                        existing_verdict=existing.verdict.value,
                        new_verdict=decision.verdict.value,
                    )
                provisional = replace(
                    request,
                    decisions=(*request.decisions, decision),
                )
                outcome = provisional.evaluate_outcome()
                new_state = outcome if outcome is not None else request.state
                updated = replace(
                    provisional,
                    state=new_state,
                    version=request.version + 1,
                )
                self._requests[request_id] = updated
                events.append(
                    ApprovalAuditEvent(
                        event_type=AuditEventType.DECISION,
                        request_id=request_id,
                        occurred_at=operation_time,
                        state=updated.state,
                        version=updated.version,
                        actor=approver,
                        details={
                            "verdict": decision.verdict.value,
                            "channel": decision.channel,
                            "decision_count": len(updated.decisions),
                        },
                    )
                )
                if outcome is not None:
                    events.append(
                        ApprovalAuditEvent(
                            event_type=AuditEventType.DECIDED,
                            request_id=request_id,
                            occurred_at=operation_time,
                            state=updated.state,
                            version=updated.version,
                            actor=approver,
                            details={"outcome": outcome.value},
                        )
                    )
                result = updated

        if expired_event is not None:
            self._emit(expired_event)
            raise ApprovalStateError(
                request_id,
                state=ApprovalState.EXPIRED.value,
                operation="decide",
            )
        for event in events:
            self._emit(event)
        if result is None:
            raise ApprovalValidationError("approval decision did not produce a request")
        return result

    def cancel(
        self,
        request_id: str,
        actor: str,
        *,
        reason: str = "",
        expected_version: int | None = None,
    ) -> ApprovalRequest:
        """Cancel a pending request as its requester or configured admin."""

        validate_identifier(request_id, field_name="request_id")
        validate_identifier(actor, field_name="actor")
        if not isinstance(reason, str) or len(reason) > MAX_CHANGE_REASON_LENGTH:
            raise ApprovalValidationError(
                f"reason must be a string of at most {MAX_CHANGE_REASON_LENGTH} characters"
            )
        if expected_version is not None and (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int)
            or expected_version < 1
        ):
            raise ApprovalValidationError("expected_version must be a positive integer")
        operation_time = self._now()
        event: ApprovalAuditEvent | None = None

        with self._lock:
            request = self._requests.get(request_id)
            if request is None:
                raise ApprovalNotFoundError(request_id)
            if actor != request.requester and not self._is_admin_locked(actor):
                raise ApprovalAuthorizationError(
                    "Only the requester or a configured admin may cancel",
                    request_id=request_id,
                    actor=actor,
                )
            if expected_version is not None and expected_version != request.version:
                raise ApprovalVersionConflictError(
                    request_id,
                    expected_version=expected_version,
                    actual_version=request.version,
                )
            if request.state is ApprovalState.CANCELLED:
                return request
            if request.is_terminal:
                raise ApprovalStateError(
                    request_id,
                    state=request.state.value,
                    operation="cancel",
                )
            updated = replace(
                request,
                state=ApprovalState.CANCELLED,
                version=request.version + 1,
            )
            self._requests[request_id] = updated
            event = ApprovalAuditEvent(
                event_type=AuditEventType.CANCELLED,
                request_id=request_id,
                occurred_at=operation_time,
                state=updated.state,
                version=updated.version,
                actor=actor,
                details={"reason_provided": bool(reason)},
            )

        if event is not None:
            self._emit(event)
        return updated

    def get(self, request_id: str) -> ApprovalRequest:
        """Return one immutable request or raise :class:`ApprovalNotFoundError`."""

        validate_identifier(request_id, field_name="request_id")
        with self._lock:
            request = self._requests.get(request_id)
            if request is None:
                raise ApprovalNotFoundError(request_id)
            return request

    get_request = get

    def _request_matches_locked(
        self,
        request: ApprovalRequest,
        *,
        states: frozenset[ApprovalState] | None,
        tenant_id: str | None,
        run_id: str | None,
        workflow_id: str | None,
        node_id: str | None,
        requester: str | None,
        group: str | None,
        target_user: str | None,
        now: datetime,
    ) -> bool:
        if states is not None and request.state not in states:
            return False
        if tenant_id is not None and request.tenant_id != tenant_id:
            return False
        if run_id is not None and request.run_id != run_id:
            return False
        if workflow_id is not None and request.workflow_id != workflow_id:
            return False
        if node_id is not None and request.node_id != node_id:
            return False
        if requester is not None and request.requester != requester:
            return False
        if group is not None and group not in request.effective_groups:
            return False
        if target_user is not None and not self._is_authorized_locked(
            request,
            target_user,
            now=now,
        ):
            return False
        return True

    def _query(
        self,
        *,
        state: ApprovalState | str | Iterable[ApprovalState | str] | None,
        tenant_id: str | None,
        run_id: str | None,
        workflow_id: str | None,
        node_id: str | None,
        requester: str | None,
        group: str | None,
        approver: str | None,
        pending_for: str | None,
        offset: int,
        limit: int,
        page: int | None,
        page_size: int | None,
        now: datetime | None,
    ) -> tuple[list[ApprovalRequest], int, int, int]:
        normalized_states = _normalize_state_filter(state)
        validated_tenant = (
            None
            if tenant_id is None
            else validate_identifier(tenant_id, field_name="tenant_id")
        )
        validated_run = None if run_id is None else validate_identifier(run_id, field_name="run_id")
        validated_workflow = (
            None
            if workflow_id is None
            else validate_identifier(workflow_id, field_name="workflow_id")
        )
        validated_node = None if node_id is None else validate_identifier(node_id, field_name="node_id")
        validated_requester = (
            None if requester is None else validate_identifier(requester, field_name="requester")
        )
        validated_group = None if group is None else validate_identifier(group, field_name="group")
        validated_approver = (
            None if approver is None else validate_identifier(approver, field_name="approver")
        )
        validated_pending = (
            None
            if pending_for is None
            else validate_identifier(pending_for, field_name="pending_for")
        )
        if (
            validated_approver is not None
            and validated_pending is not None
            and validated_approver != validated_pending
        ):
            raise ApprovalValidationError("approver and pending_for must identify the same user")
        target_user = validated_pending or validated_approver
        if target_user is not None and normalized_states is None:
            normalized_states = frozenset({ApprovalState.PENDING, ApprovalState.ESCALATED})
        normalized_offset, normalized_limit = _normalize_pagination(
            offset=offset,
            limit=limit,
            page=page,
            page_size=page_size,
        )
        comparison_time = self._now(now)
        with self._lock:
            matches = [
                request
                for request in self._requests.values()
                if self._request_matches_locked(
                    request,
                    states=normalized_states,
                    tenant_id=validated_tenant,
                    run_id=validated_run,
                    workflow_id=validated_workflow,
                    node_id=validated_node,
                    requester=validated_requester,
                    group=validated_group,
                    target_user=target_user,
                    now=comparison_time,
                )
            ]
        matches.sort(key=lambda request: (request.created_at, request.request_id))
        total = len(matches)
        return matches[normalized_offset : normalized_offset + normalized_limit], total, normalized_offset, normalized_limit

    def list(
        self,
        *,
        state: ApprovalState | str | Iterable[ApprovalState | str] | None = None,
        tenant_id: str | None = None,
        approver: str | None = None,
        pending_for: str | None = None,
        run_id: str | None = None,
        workflow_id: str | None = None,
        node_id: str | None = None,
        requester: str | None = None,
        group: str | None = None,
        offset: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
        page: int | None = None,
        page_size: int | None = None,
        now: datetime | None = None,
    ) -> list[ApprovalRequest]:
        """List immutable request snapshots using filters and pagination.

        Supplying ``approver`` or ``pending_for`` without an explicit state
        limits results to open inbox items.
        """

        items, _, _, _ = self._query(
            state=state,
            tenant_id=tenant_id,
            run_id=run_id,
            workflow_id=workflow_id,
            node_id=node_id,
            requester=requester,
            group=group,
            approver=approver,
            pending_for=pending_for,
            offset=offset,
            limit=limit,
            page=page,
            page_size=page_size,
            now=now,
        )
        return items

    list_requests = list

    def list_page(
        self,
        *,
        state: ApprovalState | str | Iterable[ApprovalState | str] | None = None,
        tenant_id: str | None = None,
        approver: str | None = None,
        pending_for: str | None = None,
        run_id: str | None = None,
        workflow_id: str | None = None,
        node_id: str | None = None,
        requester: str | None = None,
        group: str | None = None,
        offset: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
        page: int | None = None,
        page_size: int | None = None,
        now: datetime | None = None,
    ) -> ApprovalPage:
        """Return one page plus total count metadata."""

        items, total, normalized_offset, normalized_limit = self._query(
            state=state,
            tenant_id=tenant_id,
            run_id=run_id,
            workflow_id=workflow_id,
            node_id=node_id,
            requester=requester,
            group=group,
            approver=approver,
            pending_for=pending_for,
            offset=offset,
            limit=limit,
            page=page,
            page_size=page_size,
            now=now,
        )
        return ApprovalPage(
            items=tuple(items),
            total=total,
            offset=normalized_offset,
            limit=normalized_limit,
        )

    def pending_for_user(
        self,
        user_id: str,
        *,
        tenant_id: str | None = None,
        offset: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> list[ApprovalRequest]:
        """Return open requests awaiting a specific direct or group member."""

        return self.list(
            approver=user_id,
            tenant_id=tenant_id,
            offset=offset,
            limit=limit,
        )

    def pending_for_group(
        self,
        group_id: str,
        *,
        tenant_id: str | None = None,
        offset: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> list[ApprovalRequest]:
        """Return open requests routed to a specific approver group."""

        return self.list(
            group=group_id,
            state=(ApprovalState.PENDING, ApprovalState.ESCALATED),
            tenant_id=tenant_id,
            offset=offset,
            limit=limit,
        )

    def expire_due(self, now: datetime | None = None) -> tuple[ApprovalRequest, ...]:
        """Expire all open requests whose ``expires_at`` is at or before ``now``."""

        operation_time = self._now(now)
        expired: list[ApprovalRequest] = []
        events: list[ApprovalAuditEvent] = []
        with self._lock:
            open_requests = sorted(
                (request for request in self._requests.values() if request.is_open),
                key=lambda request: (request.expires_at, request.request_id),
            )
            for request in open_requests:
                if request.expires_at > operation_time:
                    continue
                updated = replace(
                    request,
                    state=ApprovalState.EXPIRED,
                    expired_at=request.expired_at or operation_time,
                    version=request.version + 1,
                )
                self._requests[request.request_id] = updated
                expired.append(updated)
                events.append(
                    ApprovalAuditEvent(
                        event_type=AuditEventType.EXPIRED,
                        request_id=updated.request_id,
                        occurred_at=operation_time,
                        state=updated.state,
                        version=updated.version,
                        actor="system",
                        details={"reason": "expiry_sweep"},
                    )
                )
        for event in events:
            self._emit(event)
        return tuple(expired)

    def stats(self, *, tenant_id: str | None = None) -> ApprovalStats:
        """Return state counts and median latency for human decisions."""

        validated_tenant = (
            None
            if tenant_id is None
            else validate_identifier(tenant_id, field_name="tenant_id")
        )
        requests = self.snapshot()
        counts = {state: 0 for state in ApprovalState}
        latencies: list[float] = []
        total = 0
        for request in requests:
            if validated_tenant is not None and request.tenant_id != validated_tenant:
                continue
            total += 1
            counts[request.state] += 1
            if (
                request.state in (ApprovalState.APPROVED, ApprovalState.REJECTED)
                and request.decisions
                and request.expired_at is None
            ):
                latency = (
                    request.decisions[-1].decided_at - request.created_at
                ).total_seconds()
                latencies.append(max(0.0, latency))
        median = float(statistics.median(latencies)) if latencies else None
        return ApprovalStats(
            total=total,
            counts_by_state=counts,
            median_decision_latency_seconds=median,
        )

    def snapshot(self) -> tuple[ApprovalRequest, ...]:
        """Return all requests as a deterministically sorted immutable snapshot."""

        with self._lock:
            requests = tuple(self._requests.values())
        return tuple(sorted(requests, key=lambda request: (request.created_at, request.request_id)))

    def add_audit_listener(self, listener: AuditListener) -> None:
        """Register an audit listener; duplicate registrations are ignored."""

        if not callable(listener):
            raise TypeError("audit listener must be callable")
        with self._lock:
            if listener not in self._audit_listeners:
                self._audit_listeners.append(listener)

    register_audit_listener = add_audit_listener
    add_audit_hook = add_audit_listener

    def remove_audit_listener(self, listener: AuditListener) -> bool:
        """Remove an audit listener and return whether it was registered."""

        with self._lock:
            try:
                self._audit_listeners.remove(listener)
            except ValueError:
                return False
            return True

    remove_audit_hook = remove_audit_listener

    def _emit(self, event: ApprovalAuditEvent) -> None:
        with self._lock:
            listeners = tuple(self._audit_listeners)
        for listener in listeners:
            try:
                listener(event)
            except Exception:
                continue

    def _apply_escalation_action(
        self,
        action: EscalationAction,
        *,
        applied_at: datetime | None = None,
    ) -> ApprovalRequest:
        """Apply one scanned escalation action and record its history."""

        action_time = self._now(applied_at)
        raw_action_type = getattr(action, "action_type", None)
        action_type = (
            raw_action_type.value
            if hasattr(raw_action_type, "value")
            else str(raw_action_type).lower()
        )
        if action.version < 1:
            raise ApprovalValidationError("escalation action version must be positive")
        events: list[ApprovalAuditEvent] = []

        with self._lock:
            request = self._requests.get(action.request_id)
            if request is None:
                raise ApprovalNotFoundError(action.request_id)
            if action.version != request.version:
                raise ApprovalVersionConflictError(
                    action.request_id,
                    expected_version=action.version,
                    actual_version=request.version,
                )
            if not request.is_open:
                raise ApprovalStateError(
                    action.request_id,
                    state=request.state.value,
                    operation="apply escalation",
                )

            if action_type == "remind":
                reminder_number = action.reminder_number or len(request.reminder_history) + 1
                record = ReminderRecord(
                    reminded_at=action_time,
                    scheduled_for=action.due_at,
                    reminder_number=reminder_number,
                )
                updated = replace(
                    request,
                    reminder_history=(*request.reminder_history, record),
                    version=request.version + 1,
                )
                events.append(
                    ApprovalAuditEvent(
                        event_type=AuditEventType.REMINDED,
                        request_id=request.request_id,
                        occurred_at=action_time,
                        state=updated.state,
                        version=updated.version,
                        actor="system",
                        details={"reminder_number": reminder_number},
                    )
                )
            elif action_type == "escalate":
                if not action.groups:
                    raise ApprovalValidationError("escalation action requires target groups")
                escalation_number = (
                    action.escalation_number or len(request.escalation_history) + 1
                )
                record = EscalationRecord(
                    escalated_at=action_time,
                    groups=tuple(action.groups),
                    escalation_number=escalation_number,
                )
                updated = replace(
                    request,
                    escalated_to_groups=(
                        *request.escalated_to_groups,
                        *record.groups,
                    ),
                    escalation_history=(*request.escalation_history, record),
                    state=ApprovalState.ESCALATED,
                    version=request.version + 1,
                )
                events.append(
                    ApprovalAuditEvent(
                        event_type=AuditEventType.ESCALATED,
                        request_id=request.request_id,
                        occurred_at=action_time,
                        state=updated.state,
                        version=updated.version,
                        actor="system",
                        details={
                            "escalation_number": escalation_number,
                            "groups": list(record.groups),
                        },
                    )
                )
            elif action_type == "expire":
                target_state = action.target_state or ApprovalState.EXPIRED
                if target_state not in (
                    ApprovalState.APPROVED,
                    ApprovalState.REJECTED,
                    ApprovalState.EXPIRED,
                ):
                    raise ApprovalValidationError(
                        "expiry action target must be APPROVED, REJECTED, or EXPIRED"
                    )
                updated = replace(
                    request,
                    state=target_state,
                    expired_at=request.expired_at or action_time,
                    version=request.version + 1,
                )
                events.append(
                    ApprovalAuditEvent(
                        event_type=AuditEventType.EXPIRED,
                        request_id=request.request_id,
                        occurred_at=action_time,
                        state=updated.state,
                        version=updated.version,
                        actor="system",
                        details={"target_state": target_state.value},
                    )
                )
                if target_state in (ApprovalState.APPROVED, ApprovalState.REJECTED):
                    events.append(
                        ApprovalAuditEvent(
                            event_type=AuditEventType.DECIDED,
                            request_id=request.request_id,
                            occurred_at=action_time,
                            state=updated.state,
                            version=updated.version,
                            actor="system",
                            details={"outcome": target_state.value, "automatic": True},
                        )
                    )
            else:
                raise ApprovalValidationError(
                    "unsupported escalation action type",
                    details={"action_type": action_type},
                )
            self._requests[action.request_id] = updated

        for event in events:
            self._emit(event)
        return updated


def ensure_utc_clock() -> datetime:
    """Default clock returning the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "AdminResolver",
    "ApprovalClock",
    "ApprovalService",
    "AuditListener",
    "ClockLike",
    "DelegationResolverProtocol",
    "MembershipResolver",
    "PairMembershipResolver",
    "SingleMembershipResolver",
]

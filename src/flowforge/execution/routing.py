"""Worker routing, sharding, constraints, and circuit-breaker selection.

The :class:`Router` combines deterministic hash policies with load-aware
selection, label and zone constraints, worker health/capacity filtering, and
per-worker circuit breakers.  The router is thread-safe and accepts an
injectable clock so cooldowns and failure windows are deterministic in tests.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from .envelope import TaskEnvelope
from .errors import (
    DuplicateWorkerError,
    ExecutionValidationError,
    NoEligibleWorkerError,
    UnknownWorkerError,
)
from .hashing import (
    ConsistentHashRing,
    HashAlgorithm,
    RingSnapshot,
    derive_hash_key,
    rendezvous_scores,
    stable_hash64,
)
from .reliability import CircuitState, MonotonicClockLike

DEFAULT_WORKER_VERSION: Final[str] = "0.8.0"
DEFAULT_FAILURE_THRESHOLD: Final[int] = 3
DEFAULT_FAILURE_COOLDOWN: Final[float] = 30.0
DEFAULT_RECENT_FAILURE_WINDOW: Final[float] = 60.0
DEFAULT_FAILURE_PENALTY: Final[float] = 0.25
DEFAULT_HALF_OPEN_MAX_PROBES: Final[int] = 1
DEFAULT_CPU_MEMORY_WEIGHT: Final[float] = 0.1
DEFAULT_HASH_DOMAIN: Final[str] = "flowforge.routing"


class RoutingPolicy(StrEnum):
    """Supported worker-selection policies."""

    CONSISTENT_HASH = "consistent_hash"
    RENDEZVOUS = "rendezvous"
    LEAST_LOADED = "least_loaded"
    ROUND_ROBIN = "round_robin"
    POWER_OF_TWO_CHOICES = "power_of_two_choices"
    LABEL_AFFINITY = "label_affinity"


_HASH_POLICIES: Final[frozenset[RoutingPolicy]] = frozenset(
    {RoutingPolicy.CONSISTENT_HASH, RoutingPolicy.RENDEZVOUS}
)


class _UnsetType:
    """Sentinel type for distinguishing omitted heartbeat fields from ``None``."""


_UNSET = _UnsetType()


def _coerce_policy(policy: RoutingPolicy | str) -> RoutingPolicy:
    """Validate and normalize a routing policy value."""

    if isinstance(policy, RoutingPolicy):
        return policy
    if not isinstance(policy, str):
        raise ExecutionValidationError(
            "policy must be a RoutingPolicy or string",
            details={"field": "policy", "value_type": type(policy).__name__},
        )
    try:
        return RoutingPolicy(policy.strip().lower())
    except ValueError as exc:
        raise ExecutionValidationError(
            f"Unsupported routing policy {policy!r}",
            details={
                "field": "policy",
                "value": policy,
                "allowed": [member.value for member in RoutingPolicy],
            },
        ) from exc


def _validate_identifier(value: object, *, field_name: str) -> str:
    """Validate a non-empty single-line identifier."""

    if not isinstance(value, str) or not value.strip():
        raise ExecutionValidationError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if "\x00" in value or "\r" in value or "\n" in value:
        raise ExecutionValidationError(
            f"{field_name} must not contain NUL, CR, or LF characters",
            details={"field": field_name},
        )
    return value


def _validate_optional_identifier(value: object, *, field_name: str) -> str | None:
    """Validate an optional identifier."""

    if value is None:
        return None
    return _validate_identifier(value, field_name=field_name)


def _coerce_positive_int(value: object, *, field_name: str) -> int:
    """Validate a positive integer, rejecting booleans."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ExecutionValidationError(
            f"{field_name} must be a positive integer",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _coerce_nonnegative_int(value: object, *, field_name: str) -> int:
    """Validate a non-negative integer, rejecting booleans."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ExecutionValidationError(
            f"{field_name} must be a non-negative integer",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _coerce_finite_float(value: object, *, field_name: str) -> float:
    """Validate a finite numeric value."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExecutionValidationError(
            f"{field_name} must be a finite number",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    number = float(value)
    if not math.isfinite(number):
        raise ExecutionValidationError(
            f"{field_name} must be finite",
            details={"field": field_name, "value": value},
        )
    return number


def _coerce_nonnegative_float(value: object, *, field_name: str) -> float:
    """Validate a finite non-negative number."""

    number = _coerce_finite_float(value, field_name=field_name)
    if number < 0.0:
        raise ExecutionValidationError(
            f"{field_name} must be a finite non-negative number",
            details={"field": field_name, "value": value},
        )
    return number


def _coerce_bool(value: object, *, field_name: str) -> bool:
    """Validate a strict boolean value."""

    if not isinstance(value, bool):
        raise ExecutionValidationError(
            f"{field_name} must be a boolean",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _coerce_labels(value: object, *, field_name: str) -> Mapping[str, str]:
    """Validate, copy, and freeze a label mapping."""

    if not isinstance(value, Mapping):
        raise ExecutionValidationError(
            f"{field_name} must be a mapping of string labels",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    normalized: dict[str, str] = {}
    for raw_key, raw_value in value.items():
        key = _validate_identifier(raw_key, field_name=f"{field_name} key")
        if not isinstance(raw_value, str):
            raise ExecutionValidationError(
                f"{field_name} values must be strings",
                details={"field": field_name, "label": key, "value_type": type(raw_value).__name__},
            )
        if "\x00" in raw_value or "\r" in raw_value or "\n" in raw_value:
            raise ExecutionValidationError(
                f"{field_name} values must not contain NUL, CR, or LF characters",
                details={"field": field_name, "label": key},
            )
        normalized[key] = raw_value
    return MappingProxyType(dict(sorted(normalized.items())))


def _normalize_forbidden_labels(value: object) -> Mapping[str, str]:
    """Normalize forbidden label inputs to key-to-value constraints.

    A value of ``"*"`` or ``None`` forbids the label regardless of its value.
    """

    if value is None:
        return MappingProxyType({})
    normalized: dict[str, str] = {}
    if isinstance(value, str):
        key = _validate_identifier(value, field_name="forbidden_labels key")
        normalized[key] = "*"
    elif isinstance(value, Mapping):
        for raw_key, raw_value in value.items():
            key = _validate_identifier(raw_key, field_name="forbidden_labels key")
            if raw_value is None or raw_value in ("", "*"):
                normalized[key] = "*"
            elif isinstance(raw_value, str):
                if "\x00" in raw_value or "\r" in raw_value or "\n" in raw_value:
                    raise ExecutionValidationError(
                        "forbidden label values must be single-line strings",
                        details={"field": "forbidden_labels", "label": key},
                    )
                normalized[key] = raw_value
            else:
                raise ExecutionValidationError(
                    "forbidden label values must be strings or None",
                    details={
                        "field": "forbidden_labels",
                        "label": key,
                        "value_type": type(raw_value).__name__,
                    },
                )
    elif isinstance(value, Iterable) and not isinstance(value, (bytes, bytearray)):
        for raw_key in value:
            key = _validate_identifier(raw_key, field_name="forbidden_labels key")
            if key in normalized:
                raise ExecutionValidationError(
                    f"Duplicate forbidden label {key!r}",
                    details={"field": "forbidden_labels", "label": key},
                )
            normalized[key] = "*"
    else:
        raise ExecutionValidationError(
            "forbidden_labels must be a mapping, iterable of labels, or None",
            details={"field": "forbidden_labels", "value_type": type(value).__name__},
        )
    return MappingProxyType(dict(sorted(normalized.items())))


def _resolve_clock(clock: MonotonicClockLike) -> Callable[[], float]:
    """Resolve a monotonic, datetime, or callable clock into seconds."""

    if clock is None:
        return time.monotonic
    if hasattr(clock, "monotonic") and callable(getattr(clock, "monotonic")):
        raw = clock.monotonic  # type: ignore[union-attr]
    elif hasattr(clock, "now") and callable(getattr(clock, "now")):
        raw = clock.now  # type: ignore[union-attr]
    elif callable(clock):
        raw = clock
    else:
        raise ExecutionValidationError(
            "clock must provide monotonic()/now() or be callable",
            details={"field": "clock", "value_type": type(clock).__name__},
        )

    def read() -> float:
        value = raw()
        if isinstance(value, datetime):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ExecutionValidationError(
                    "clock returned a timezone-naive datetime",
                    details={"field": "clock"},
                )
            return value.astimezone(timezone.utc).timestamp()
        return _coerce_finite_float(value, field_name="clock")

    return read


def _coerce_timestamp(value: object, *, field_name: str = "now") -> float:
    """Validate an explicit clock timestamp."""

    return _coerce_finite_float(value, field_name=field_name)


def _validate_route_key(value: object, *, field_name: str = "key") -> str:
    """Validate a string routing key."""

    if not isinstance(value, str) or value == "":
        raise ExecutionValidationError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if "\x00" in value:
        raise ExecutionValidationError(
            f"{field_name} must not contain NUL characters",
            details={"field": field_name},
        )
    return value


@dataclass(frozen=True, slots=True)
class WorkerNode:
    """Immutable worker snapshot used as a routing candidate.

    ``capacity`` is the maximum number of concurrent tasks.  ``cpu_hint`` and
    ``mem_hint`` are non-negative normalized load hints; they are clamped to
    ``1.0`` when incorporated into load scores so larger external estimates
    remain accepted without dominating scheduling decisions.
    """

    worker_id: str
    capacity: int = 1
    labels: Mapping[str, str] = field(default_factory=dict)
    zone: str | None = None
    version: str = DEFAULT_WORKER_VERSION
    healthy: bool = True
    running_tasks: int = 0
    cpu_hint: float = 0.0
    mem_hint: float = 0.0

    def __post_init__(self) -> None:
        worker_id = _validate_identifier(self.worker_id, field_name="worker_id")
        capacity = _coerce_positive_int(self.capacity, field_name="capacity")
        labels = _coerce_labels(self.labels, field_name="labels")
        zone = _validate_optional_identifier(self.zone, field_name="zone")
        version = _validate_identifier(self.version, field_name="version")
        healthy = _coerce_bool(self.healthy, field_name="healthy")
        running_tasks = _coerce_nonnegative_int(
            self.running_tasks,
            field_name="running_tasks",
        )
        cpu_hint = _coerce_nonnegative_float(self.cpu_hint, field_name="cpu_hint")
        mem_hint = _coerce_nonnegative_float(self.mem_hint, field_name="mem_hint")
        object.__setattr__(self, "worker_id", worker_id)
        object.__setattr__(self, "capacity", capacity)
        object.__setattr__(self, "labels", labels)
        object.__setattr__(self, "zone", zone)
        object.__setattr__(self, "version", version)
        object.__setattr__(self, "healthy", healthy)
        object.__setattr__(self, "running_tasks", running_tasks)
        object.__setattr__(self, "cpu_hint", cpu_hint)
        object.__setattr__(self, "mem_hint", mem_hint)

    @property
    def running(self) -> int:
        """Alias for :attr:`running_tasks`."""

        return self.running_tasks

    @property
    def available_capacity(self) -> int:
        """Return free task slots, bounded below by zero."""

        return max(0, self.capacity - self.running_tasks)

    @property
    def load(self) -> float:
        """Return running-task utilization in the range 0..1 for eligible nodes."""

        return self.running_tasks / self.capacity

    @property
    def cpu_load(self) -> float:
        """Alias for :attr:`cpu_hint`."""

        return self.cpu_hint

    @property
    def memory_load(self) -> float:
        """Alias for :attr:`mem_hint`."""

        return self.mem_hint

    @property
    def mem(self) -> float:
        """Short alias for :attr:`mem_hint`."""

        return self.mem_hint


@dataclass(frozen=True, slots=True)
class RoutingConstraints:
    """Constraints and preferences applied to routing candidate selection."""

    required_labels: Mapping[str, str] = field(default_factory=dict)
    forbidden_labels: Mapping[str, str] = field(default_factory=dict)
    preferred_zone: str | None = None
    preferred_labels: Mapping[str, str] = field(default_factory=dict)
    allow_zone_fallback: bool = True

    def __post_init__(self) -> None:
        required = _coerce_labels(self.required_labels, field_name="required_labels")
        forbidden = _normalize_forbidden_labels(self.forbidden_labels)
        preferred = _coerce_labels(self.preferred_labels, field_name="preferred_labels")
        preferred_zone = _validate_optional_identifier(
            self.preferred_zone,
            field_name="preferred_zone",
        )
        allow_zone_fallback = _coerce_bool(
            self.allow_zone_fallback,
            field_name="allow_zone_fallback",
        )
        object.__setattr__(self, "required_labels", required)
        object.__setattr__(self, "forbidden_labels", forbidden)
        object.__setattr__(self, "preferred_zone", preferred_zone)
        object.__setattr__(self, "preferred_labels", preferred)
        object.__setattr__(self, "allow_zone_fallback", allow_zone_fallback)


def _coerce_constraints(
    constraints: RoutingConstraints | Mapping[str, object] | None,
) -> RoutingConstraints:
    """Convert a constraints mapping or model into :class:`RoutingConstraints`."""

    if constraints is None:
        return RoutingConstraints()
    if isinstance(constraints, RoutingConstraints):
        return constraints
    if not isinstance(constraints, Mapping):
        raise ExecutionValidationError(
            "constraints must be RoutingConstraints, a mapping, or None",
            details={"field": "constraints", "value_type": type(constraints).__name__},
        )
    normalized: dict[str, object] = {}
    for raw_key, value in constraints.items():
        key = _validate_identifier(raw_key, field_name="constraints key")
        aliases = {
            "required": "required_labels",
            "required_labels": "required_labels",
            "forbidden": "forbidden_labels",
            "forbidden_labels": "forbidden_labels",
            "zone": "preferred_zone",
            "preferred_zone": "preferred_zone",
            "affinity_labels": "preferred_labels",
            "preferred_labels": "preferred_labels",
            "zone_fallback": "allow_zone_fallback",
            "allow_zone_fallback": "allow_zone_fallback",
        }
        if key not in aliases:
            raise ExecutionValidationError(
                f"Unknown routing constraint {key!r}",
                details={
                    "field": "constraints",
                    "key": key,
                    "allowed": sorted(set(aliases.values())),
                },
            )
        normalized[aliases[key]] = value
    return RoutingConstraints(**normalized)


@dataclass(frozen=True, slots=True)
class CandidateScore:
    """Detailed evaluation of one registered worker for a route request."""

    worker_id: str
    score: float | None
    eligible: bool
    selected: bool
    reason: str
    load_score: float
    running_tasks: int
    capacity: int
    circuit_state: CircuitState
    label_matches: int = 0


@dataclass(frozen=True, slots=True)
class RoutingDecision:
    """Immutable result of a routing request with an explanation."""

    worker: WorkerNode
    policy: RoutingPolicy
    reason: str
    key: str
    score: float
    candidate_scores: Mapping[str, float]
    candidates: tuple[CandidateScore, ...]
    sticky: bool = False
    zone_fallback: bool = False
    probe: bool = False
    sampled_workers: tuple[str, ...] = ()

    @property
    def worker_id(self) -> str:
        """Return the selected worker identifier."""

        return self.worker.worker_id

    @property
    def node(self) -> WorkerNode:
        """Alias for :attr:`worker`."""

        return self.worker

    @property
    def scores(self) -> Mapping[str, float]:
        """Alias for :attr:`candidate_scores`."""

        return self.candidate_scores

    @property
    def evaluations(self) -> tuple[CandidateScore, ...]:
        """Alias for :attr:`candidates`."""

        return self.candidates


@dataclass(frozen=True, slots=True)
class NodeRoutingStats:
    """Per-worker counters and circuit-breaker state."""

    worker_id: str
    routes: int
    failures: int
    successes: int
    consecutive_failures: int
    recent_failures: int
    circuit_state: CircuitState
    retry_after: float
    last_routed_at: float | None
    last_heartbeat_at: float | None


@dataclass(frozen=True, slots=True)
class PolicyRoutingStats:
    """Per-policy routing counters."""

    policy: RoutingPolicy
    routes: int
    rejected: int

    @property
    def route_count(self) -> int:
        """Alias for :attr:`routes`."""

        return self.routes


@dataclass(frozen=True, slots=True)
class RouterStats:
    """Aggregate router statistics partitioned by policy and node."""

    total_routes: int
    rejected_routes: int
    zone_fallbacks: int
    half_open_probes: int
    rebalance_plans: int
    worker_count: int
    healthy_worker_count: int
    open_circuits: int
    half_open_circuits: int
    routes_by_policy: Mapping[str, int]
    routes_by_worker: Mapping[str, int]
    policy_stats: Mapping[str, PolicyRoutingStats]
    node_stats: Mapping[str, NodeRoutingStats]

    @property
    def attempted_routes(self) -> int:
        """Return successful plus rejected routing attempts."""

        return self.total_routes + self.rejected_routes

    @property
    def routes(self) -> int:
        """Alias for :attr:`total_routes`."""

        return self.total_routes


@dataclass(frozen=True, slots=True)
class RebalanceMove:
    """One key whose ownership changes after a topology update."""

    key: str
    previous_worker: str | None
    new_worker: str | None


@dataclass(frozen=True, slots=True)
class RebalancePlan:
    """Deterministic ownership-movement plan for a topology change.

    ``estimated_movement_ratio`` is the expected fraction of uniformly
    distributed keys remapped by the topology change.  ``movement_bound`` adds
    a one-sided 99% Hoeffding sampling allowance for the evaluated key count
    and is capped at ``1.0``.  For consistent hashing, movement is confined to
    the arcs owned by added or removed nodes.
    """

    policy: RoutingPolicy
    trigger: str
    added_workers: tuple[str, ...]
    removed_workers: tuple[str, ...]
    keys_evaluated: int
    moves: tuple[RebalanceMove, ...]
    estimated_movement_ratio: float
    movement_bound: float
    estimated_keys_moved: int

    @property
    def keys_moved(self) -> int:
        """Return the actual number of evaluated keys that moved."""

        return len(self.moves)

    @property
    def moved_keys(self) -> tuple[str, ...]:
        """Return the identifiers of keys whose assignment changed."""

        return tuple(move.key for move in self.moves)

    @property
    def movement_ratio(self) -> float:
        """Return the observed fraction of evaluated keys that moved."""

        if self.keys_evaluated == 0:
            return 0.0
        return self.keys_moved / self.keys_evaluated

    @property
    def unchanged_keys(self) -> int:
        """Return the number of evaluated keys retaining their assignment."""

        return self.keys_evaluated - self.keys_moved

    @property
    def within_bound(self) -> bool:
        """Return whether observed movement is within the planned bound."""

        return self.movement_ratio <= self.movement_bound


@dataclass(slots=True)
class _CircuitRecord:
    """Mutable circuit-breaker state protected by the router lock."""

    consecutive_failures: int = 0
    recent_failures: deque[float] = field(default_factory=deque)
    state: CircuitState = CircuitState.CLOSED
    opened_at: float | None = None
    open_until: float | None = None
    probe_in_flight: int = 0
    last_failure_at: float | None = None
    last_success_at: float | None = None


@dataclass(slots=True)
class _WorkingCandidate:
    """Mutable candidate evaluation reused while building a decision."""

    node: WorkerNode
    circuit: _CircuitRecord
    load_score: float
    label_matches: int
    eligible: bool = True
    reason: str = "eligible"
    score: float | None = None


@dataclass(frozen=True, slots=True)
class _TopologySnapshot:
    """Topology captured immediately before a join/leave update."""

    nodes: Mapping[str, WorkerNode]
    ring: RingSnapshot
    routed_keys: Mapping[str, str]


class Router:
    """Thread-safe task-to-worker router with sharding and health controls.

    Hash policies provide deterministic sticky routing keyed by tenant and
    workflow for envelopes (or by the supplied string key).  Non-hash policies
    score eligible workers using running utilization, decayed recent failures,
    and optional CPU/memory load hints.  Consecutive failures open a per-worker
    circuit; after the cooldown a single half-open probe is admitted.
    """

    def __init__(
        self,
        workers: Iterable[WorkerNode] | None = None,
        *,
        policy: RoutingPolicy | str = RoutingPolicy.LEAST_LOADED,
        replicas: int = 160,
        algorithm: HashAlgorithm | str = HashAlgorithm.SHA256,
        hash_seed: int = 0,
        hash_domain: str = DEFAULT_HASH_DOMAIN,
        clock: MonotonicClockLike = None,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        failure_cooldown: float = DEFAULT_FAILURE_COOLDOWN,
        recent_failure_window: float = DEFAULT_RECENT_FAILURE_WINDOW,
        failure_penalty: float = DEFAULT_FAILURE_PENALTY,
        half_open_max_probes: int = DEFAULT_HALF_OPEN_MAX_PROBES,
        cpu_memory_weight: float = DEFAULT_CPU_MEMORY_WEIGHT,
    ) -> None:
        self._policy = _coerce_policy(policy)
        self._replicas = _coerce_positive_int(replicas, field_name="replicas")
        self._algorithm = (
            algorithm
            if isinstance(algorithm, HashAlgorithm)
            else _coerce_algorithm_name(algorithm)
        )
        self._hash_seed = _coerce_nonnegative_int(hash_seed, field_name="hash_seed")
        self._hash_domain = _validate_identifier(hash_domain, field_name="hash_domain")
        self._clock = _resolve_clock(clock)
        self._failure_threshold = _coerce_positive_int(
            failure_threshold,
            field_name="failure_threshold",
        )
        self._failure_cooldown = _coerce_nonnegative_float(
            failure_cooldown,
            field_name="failure_cooldown",
        )
        self._recent_failure_window = _coerce_nonnegative_float(
            recent_failure_window,
            field_name="recent_failure_window",
        )
        self._failure_penalty = _coerce_nonnegative_float(
            failure_penalty,
            field_name="failure_penalty",
        )
        self._half_open_max_probes = _coerce_positive_int(
            half_open_max_probes,
            field_name="half_open_max_probes",
        )
        self._cpu_memory_weight = _coerce_nonnegative_float(
            cpu_memory_weight,
            field_name="cpu_memory_weight",
        )
        self._lock = threading.RLock()
        self._ring = ConsistentHashRing(
            replicas=self._replicas,
            algorithm=self._algorithm,
            seed=self._hash_seed,
        )
        self._nodes: dict[str, WorkerNode] = {}
        self._circuits: dict[str, _CircuitRecord] = {}
        self._last_heartbeat_at: dict[str, float] = {}
        self._node_routes: dict[str, int] = {}
        self._node_failures: dict[str, int] = {}
        self._node_successes: dict[str, int] = {}
        self._last_routed_at: dict[str, float | None] = {}
        self._policy_routes: dict[RoutingPolicy, int] = {
            member: 0 for member in RoutingPolicy
        }
        self._policy_rejected: dict[RoutingPolicy, int] = {
            member: 0 for member in RoutingPolicy
        }
        self._round_robin_counters: dict[RoutingPolicy, int] = {
            member: 0 for member in RoutingPolicy
        }
        self._total_routes = 0
        self._rejected_routes = 0
        self._zone_fallbacks = 0
        self._half_open_probes = 0
        self._rebalance_plans = 0
        self._routed_keys: dict[str, str] = {}
        self._baseline: _TopologySnapshot | None = None
        self._rebalance_trigger = "none"
        self._rebalance_added: tuple[str, ...] = ()
        self._rebalance_removed: tuple[str, ...] = ()

        if workers is not None:
            if isinstance(workers, (str, bytes)):
                raise ExecutionValidationError(
                    "workers must be an iterable of WorkerNode instances",
                    details={"field": "workers", "value_type": type(workers).__name__},
                )
            initial_nodes: list[WorkerNode] = []
            seen_ids: set[str] = set()
            for node in workers:
                if not isinstance(node, WorkerNode):
                    raise ExecutionValidationError(
                        "workers must contain WorkerNode instances",
                        details={"value_type": type(node).__name__},
                    )
                if node.worker_id in seen_ids:
                    raise DuplicateWorkerError(node.worker_id)
                seen_ids.add(node.worker_id)
                initial_nodes.append(node)
            now = self._clock()
            for node in initial_nodes:
                self._insert_initial_node_locked(node, now)

    @property
    def policy(self) -> RoutingPolicy:
        """Return the active routing policy."""

        with self._lock:
            return self._policy

    @property
    def workers(self) -> tuple[WorkerNode, ...]:
        """Return registered workers sorted by worker ID."""

        with self._lock:
            return tuple(self._nodes[worker_id] for worker_id in sorted(self._nodes))

    def __len__(self) -> int:
        """Return the number of registered workers."""

        with self._lock:
            return len(self._nodes)

    def __contains__(self, worker_id: object) -> bool:
        """Return whether ``worker_id`` is registered."""

        with self._lock:
            return worker_id in self._nodes

    def set_policy(self, policy: RoutingPolicy | str) -> RoutingPolicy:
        """Change the active routing policy and clear topology-plan history."""

        normalized = _coerce_policy(policy)
        with self._lock:
            self._policy = normalized
            self._baseline = None
            self._rebalance_trigger = "none"
            self._rebalance_added = ()
            self._rebalance_removed = ()
            return normalized

    def _insert_initial_node_locked(self, node: WorkerNode, now: float) -> None:
        """Insert a constructor-supplied node without recording a topology plan."""

        worker_id = node.worker_id
        self._nodes[worker_id] = node
        self._circuits[worker_id] = _CircuitRecord()
        self._last_heartbeat_at[worker_id] = now
        self._node_routes[worker_id] = 0
        self._node_failures[worker_id] = 0
        self._node_successes[worker_id] = 0
        self._last_routed_at[worker_id] = None
        self._ring.add_node(worker_id, 1.0)

    def _capture_baseline_locked(
        self,
        trigger: str,
        *,
        added: tuple[str, ...] = (),
        removed: tuple[str, ...] = (),
    ) -> None:
        """Capture the current topology before mutating membership."""

        self._baseline = _TopologySnapshot(
            nodes=MappingProxyType(dict(self._nodes)),
            ring=self._ring.snapshot(),
            routed_keys=MappingProxyType(dict(self._routed_keys)),
        )
        self._rebalance_trigger = trigger
        self._rebalance_added = added
        self._rebalance_removed = removed

    def register(self, node: WorkerNode, *, replace: bool = False) -> WorkerNode:
        """Register a worker node, optionally replacing an existing worker ID."""

        if not isinstance(node, WorkerNode):
            raise ExecutionValidationError(
                "node must be a WorkerNode",
                details={"value_type": type(node).__name__},
            )
        if not isinstance(replace, bool):
            raise ExecutionValidationError(
                "replace must be a boolean",
                details={"field": "replace", "value_type": type(replace).__name__},
            )
        with self._lock:
            worker_id = node.worker_id
            if worker_id in self._nodes and not replace:
                raise DuplicateWorkerError(worker_id)
            if worker_id in self._nodes:
                self._capture_baseline_locked("update")
                self._nodes[worker_id] = node
                self._ring.add_node(worker_id, 1.0)
            else:
                self._capture_baseline_locked("join", added=(worker_id,))
                self._nodes[worker_id] = node
                self._circuits[worker_id] = _CircuitRecord()
                self._node_routes[worker_id] = 0
                self._node_failures[worker_id] = 0
                self._node_successes[worker_id] = 0
                self._last_routed_at[worker_id] = None
                self._ring.add_node(worker_id, 1.0)
            self._last_heartbeat_at[worker_id] = self._clock()
            return node

    def register_many(self, nodes: Iterable[WorkerNode]) -> tuple[WorkerNode, ...]:
        """Register multiple new workers atomically as one topology join."""

        if isinstance(nodes, (str, bytes)):
            raise ExecutionValidationError(
                "nodes must be an iterable of WorkerNode instances",
                details={"field": "nodes", "value_type": type(nodes).__name__},
            )
        batch = list(nodes)
        seen: set[str] = set()
        for node in batch:
            if not isinstance(node, WorkerNode):
                raise ExecutionValidationError(
                    "nodes must contain WorkerNode instances",
                    details={"value_type": type(node).__name__},
                )
            if node.worker_id in seen:
                raise DuplicateWorkerError(node.worker_id)
            seen.add(node.worker_id)
        with self._lock:
            for node in batch:
                if node.worker_id in self._nodes:
                    raise DuplicateWorkerError(node.worker_id)
            if not batch:
                return ()
            self._capture_baseline_locked(
                "join",
                added=tuple(node.worker_id for node in batch),
            )
            now = self._clock()
            for node in batch:
                self._insert_initial_node_locked(node, now)
            return tuple(batch)

    def deregister(self, worker_id: str, *, missing_ok: bool = False) -> WorkerNode | None:
        """Remove a worker and return its prior node snapshot.

        An unknown worker raises :class:`UnknownWorkerError` unless
        ``missing_ok=True``, in which case ``None`` is returned.
        """

        normalized_id = _validate_identifier(worker_id, field_name="worker_id")
        if not isinstance(missing_ok, bool):
            raise ExecutionValidationError(
                "missing_ok must be a boolean",
                details={"field": "missing_ok", "value_type": type(missing_ok).__name__},
            )
        with self._lock:
            if normalized_id not in self._nodes:
                if missing_ok:
                    return None
                raise UnknownWorkerError(normalized_id, operation="deregister")
            self._capture_baseline_locked("leave", removed=(normalized_id,))
            removed = self._nodes.pop(normalized_id)
            self._ring.remove_node(normalized_id)
            self._circuits.pop(normalized_id, None)
            self._last_heartbeat_at.pop(normalized_id, None)
            self._node_routes.pop(normalized_id, None)
            self._node_failures.pop(normalized_id, None)
            self._node_successes.pop(normalized_id, None)
            self._last_routed_at.pop(normalized_id, None)
            return removed

    def _require_worker_locked(
        self,
        worker_id: object,
        *,
        operation: str,
    ) -> tuple[str, WorkerNode]:
        """Validate and retrieve one worker while holding the router lock."""

        normalized_id = _validate_identifier(worker_id, field_name="worker_id")
        node = self._nodes.get(normalized_id)
        if node is None:
            raise UnknownWorkerError(normalized_id, operation=operation)
        return normalized_id, node

    def get_worker(self, worker_id: str) -> WorkerNode:
        """Return the current immutable snapshot for one worker."""

        with self._lock:
            return self._require_worker_locked(worker_id, operation="lookup")[1]

    def heartbeat(
        self,
        worker_id: str,
        *,
        healthy: bool | None = None,
        running_tasks: int | None = None,
        capacity: int | None = None,
        labels: Mapping[str, str] | None = None,
        zone: str | None | _UnsetType = _UNSET,
        version: str | None = None,
        cpu_hint: float | None = None,
        mem_hint: float | None = None,
    ) -> WorkerNode:
        """Record a heartbeat and atomically update any supplied worker fields."""

        with self._lock:
            normalized_id, current = self._require_worker_locked(
                worker_id,
                operation="heartbeat",
            )
            updates: dict[str, object] = {}
            if healthy is not None:
                updates["healthy"] = healthy
            if running_tasks is not None:
                updates["running_tasks"] = running_tasks
            if capacity is not None:
                updates["capacity"] = capacity
            if labels is not None:
                updates["labels"] = labels
            if not isinstance(zone, _UnsetType):
                updates["zone"] = zone
            if version is not None:
                updates["version"] = version
            if cpu_hint is not None:
                updates["cpu_hint"] = cpu_hint
            if mem_hint is not None:
                updates["mem_hint"] = mem_hint
            updated = replace(current, **updates) if updates else current
            self._nodes[normalized_id] = updated
            self._last_heartbeat_at[normalized_id] = self._clock()
            return updated

    heartbeat_update = heartbeat
    update_worker = heartbeat

    def _refresh_circuit_locked(self, record: _CircuitRecord, now: float) -> None:
        """Advance an open circuit to half-open once its cooldown expires."""

        if (
            record.state is CircuitState.OPEN
            and record.open_until is not None
            and now >= record.open_until
        ):
            record.state = CircuitState.HALF_OPEN
            record.probe_in_flight = 0

    def _prune_recent_failures_locked(
        self,
        record: _CircuitRecord,
        now: float,
    ) -> None:
        """Discard failures older than the configured rolling scoring window."""

        while (
            record.recent_failures
            and now - record.recent_failures[0] > self._recent_failure_window
        ):
            record.recent_failures.popleft()

    def _load_score_locked(self, node: WorkerNode, record: _CircuitRecord) -> float:
        """Compute lower-is-better load from utilization, failures, and hints."""

        utilization = node.running_tasks / node.capacity
        failure_load = len(record.recent_failures) * self._failure_penalty
        hint_load = self._cpu_memory_weight * (
            min(1.0, node.cpu_hint) + min(1.0, node.mem_hint)
        ) / 2.0
        return utilization + failure_load + hint_load

    def record_failure(self, worker_id: str) -> CircuitState:
        """Record a task failure and open the worker's circuit at threshold."""

        with self._lock:
            normalized_id, _ = self._require_worker_locked(
                worker_id,
                operation="record_failure",
            )
            now = self._clock()
            record = self._circuits[normalized_id]
            self._refresh_circuit_locked(record, now)
            record.consecutive_failures += 1
            record.recent_failures.append(now)
            record.last_failure_at = now
            record.probe_in_flight = 0
            self._prune_recent_failures_locked(record, now)
            if (
                record.state is CircuitState.HALF_OPEN
                or record.consecutive_failures >= self._failure_threshold
            ):
                record.state = CircuitState.OPEN
                record.opened_at = now
                record.open_until = now + self._failure_cooldown
            self._node_failures[normalized_id] += 1
            return record.state

    def record_success(self, worker_id: str) -> CircuitState:
        """Record a task success, reset consecutive failures, and close circuit."""

        with self._lock:
            normalized_id, _ = self._require_worker_locked(
                worker_id,
                operation="record_success",
            )
            now = self._clock()
            record = self._circuits[normalized_id]
            record.consecutive_failures = 0
            record.probe_in_flight = 0
            record.state = CircuitState.CLOSED
            record.opened_at = None
            record.open_until = None
            record.last_success_at = now
            self._node_successes[normalized_id] += 1
            return record.state

    def reset_circuit(self, worker_id: str) -> CircuitState:
        """Reset all failure and circuit state for one worker."""

        with self._lock:
            normalized_id, _ = self._require_worker_locked(
                worker_id,
                operation="reset_circuit",
            )
            self._circuits[normalized_id] = _CircuitRecord()
            return CircuitState.CLOSED

    def circuit_state(
        self,
        worker_id: str,
        *,
        now: float | None = None,
    ) -> CircuitState:
        """Return the refreshed circuit state for one worker."""

        with self._lock:
            normalized_id, _ = self._require_worker_locked(
                worker_id,
                operation="circuit_state",
            )
            current = self._clock() if now is None else _coerce_timestamp(now)
            record = self._circuits[normalized_id]
            self._refresh_circuit_locked(record, current)
            return record.state

    def retry_after(self, worker_id: str, *, now: float | None = None) -> float:
        """Return seconds until an open circuit may issue a half-open probe."""

        with self._lock:
            normalized_id, _ = self._require_worker_locked(
                worker_id,
                operation="retry_after",
            )
            current = self._clock() if now is None else _coerce_timestamp(now)
            record = self._circuits[normalized_id]
            self._refresh_circuit_locked(record, current)
            if record.state is CircuitState.OPEN and record.open_until is not None:
                return max(0.0, record.open_until - current)
            return 0.0

    def _extract_route_key_locked(self, key_or_envelope: str | TaskEnvelope) -> str:
        """Return an explicit key or derive a tenant/workflow sticky key."""

        if isinstance(key_or_envelope, TaskEnvelope):
            return derive_hash_key(
                key_or_envelope.tenant_id,
                key_or_envelope.workflow_id,
                None,
                domain=f"{self._hash_domain}.sticky",
            )
        return _validate_route_key(key_or_envelope)

    def _evaluate_candidates_locked(
        self,
        constraints: RoutingConstraints,
        now: float,
    ) -> list[_WorkingCandidate]:
        """Evaluate health, capacity, labels, and circuits for every worker."""

        evaluations: list[_WorkingCandidate] = []
        for worker_id in sorted(self._nodes):
            node = self._nodes[worker_id]
            record = self._circuits[worker_id]
            self._refresh_circuit_locked(record, now)
            self._prune_recent_failures_locked(record, now)
            label_matches = sum(
                1
                for label, value in constraints.preferred_labels.items()
                if node.labels.get(label) == value
            )
            load_score = self._load_score_locked(node, record)
            candidate = _WorkingCandidate(
                node=node,
                circuit=record,
                load_score=load_score,
                label_matches=label_matches,
            )
            evaluations.append(candidate)
            if not node.healthy:
                candidate.eligible = False
                candidate.reason = "unhealthy"
                continue
            if node.running_tasks >= node.capacity:
                candidate.eligible = False
                candidate.reason = "capacity_exhausted"
                continue
            label_failure = self._label_failure(node, constraints)
            if label_failure is not None:
                candidate.eligible = False
                candidate.reason = label_failure
                continue
            if record.state is CircuitState.OPEN:
                candidate.eligible = False
                candidate.reason = "circuit_open"
                continue
            if (
                record.state is CircuitState.HALF_OPEN
                and record.probe_in_flight >= self._half_open_max_probes
            ):
                candidate.eligible = False
                candidate.reason = "half_open_probe_in_flight"
        return evaluations

    @staticmethod
    def _label_failure(
        node: WorkerNode,
        constraints: RoutingConstraints,
    ) -> str | None:
        """Return a stable exclusion reason when labels do not satisfy constraints."""

        for label, expected in constraints.required_labels.items():
            actual = node.labels.get(label)
            if actual is None or (expected != "*" and actual != expected):
                return f"missing_required_label:{label}"
        for label, forbidden in constraints.forbidden_labels.items():
            actual = node.labels.get(label)
            if actual is not None and (forbidden == "*" or actual == forbidden):
                return f"forbidden_label:{label}"
        return None

    def _score_candidates_locked(
        self,
        pool: list[_WorkingCandidate],
        key: str,
    ) -> dict[str, float]:
        """Compute lower-is-better candidate scores for the active policy."""

        pool_ids = [candidate.node.worker_id for candidate in pool]
        policy = self._policy
        if policy is RoutingPolicy.CONSISTENT_HASH:
            snapshot = self._ring.snapshot()
            if snapshot.total_virtual_nodes == 0:
                return {worker_id: float(index) for index, worker_id in enumerate(pool_ids)}
            ring_order = snapshot.get_nodes(key, len(snapshot.node_weights))
            eligible_set = set(pool_ids)
            ordered = [worker_id for worker_id in ring_order if worker_id in eligible_set]
            ordered.extend(sorted(eligible_set - set(ordered)))
            return {worker_id: float(index) for index, worker_id in enumerate(ordered)}
        if policy is RoutingPolicy.RENDEZVOUS:
            return rendezvous_scores(
                key,
                {worker_id: 1.0 for worker_id in sorted(pool_ids)},
                algorithm=self._algorithm,
                domain=f"{self._hash_domain}.rendezvous",
                seed=self._hash_seed,
            )
        if policy is RoutingPolicy.LABEL_AFFINITY:
            return {
                candidate.node.worker_id: (
                    -float(candidate.label_matches)
                    + 0.999 * (candidate.load_score / (1.0 + candidate.load_score))
                )
                for candidate in pool
            }
        if policy is RoutingPolicy.ROUND_ROBIN:
            ordered_ids = sorted(pool_ids)
            return {
                worker_id: float(index)
                for index, worker_id in enumerate(ordered_ids)
            }
        return {
            candidate.node.worker_id: candidate.load_score
            for candidate in pool
        }

    def _select_candidate_locked(
        self,
        selection_pool: list[_WorkingCandidate],
        scores: Mapping[str, float],
        key: str,
    ) -> tuple[_WorkingCandidate, tuple[str, ...]]:
        """Select one candidate deterministically from the eligible pool."""

        policy = self._policy
        if policy is RoutingPolicy.ROUND_ROBIN:
            ordered = sorted(
                selection_pool,
                key=lambda candidate: candidate.node.worker_id,
            )
            index = self._round_robin_counters[policy] % len(ordered)
            self._round_robin_counters[policy] += 1
            return ordered[index], ()
        if policy is RoutingPolicy.POWER_OF_TWO_CHOICES:
            ordered = sorted(
                selection_pool,
                key=lambda candidate: candidate.node.worker_id,
            )
            if len(ordered) == 1:
                return ordered[0], ()
            first_hash = stable_hash64(
                key,
                algorithm=self._algorithm,
                domain=f"{self._hash_domain}.p2c.0",
                seed=self._hash_seed,
            )
            second_hash = stable_hash64(
                key,
                algorithm=self._algorithm,
                domain=f"{self._hash_domain}.p2c.1",
                seed=self._hash_seed,
            )
            first_index = first_hash % len(ordered)
            second_index = second_hash % len(ordered)
            if second_index == first_index:
                second_index = (first_index + 1) % len(ordered)
            sampled = (ordered[first_index], ordered[second_index])

            def tie_rank(candidate: _WorkingCandidate) -> tuple[float, int, str]:
                """Return a deterministic equal-load ordering for one candidate."""

                worker_id = candidate.node.worker_id
                tie_hash = stable_hash64(
                    f"{key}\x00{worker_id}",
                    algorithm=self._algorithm,
                    domain=f"{self._hash_domain}.p2c.tie",
                    seed=self._hash_seed,
                )
                return scores[worker_id], tie_hash, worker_id

            selected = min(
                sampled,
                key=tie_rank,
            )
            return selected, tuple(candidate.node.worker_id for candidate in sampled)
        selected = min(
            selection_pool,
            key=lambda candidate: (
                scores[candidate.node.worker_id],
                candidate.node.worker_id,
            ),
        )
        return selected, ()

    def route(
        self,
        key_or_envelope: str | TaskEnvelope,
        constraints: RoutingConstraints | Mapping[str, object] | None = None,
    ) -> RoutingDecision:
        """Route a key or task envelope and return an explained decision."""

        normalized_constraints = _coerce_constraints(constraints)
        with self._lock:
            key = self._extract_route_key_locked(key_or_envelope)
            now = self._clock()
            evaluations = self._evaluate_candidates_locked(
                normalized_constraints,
                now,
            )
            base_eligible = [candidate for candidate in evaluations if candidate.eligible]
            preferred_zone = normalized_constraints.preferred_zone
            zone_fallback = False
            if preferred_zone is not None:
                preferred = [
                    candidate
                    for candidate in base_eligible
                    if candidate.node.zone == preferred_zone
                ]
                if preferred:
                    for candidate in base_eligible:
                        if candidate.node.zone != preferred_zone:
                            candidate.eligible = False
                            candidate.reason = "not_preferred_zone"
                    pool = preferred
                elif normalized_constraints.allow_zone_fallback:
                    pool = base_eligible
                    zone_fallback = bool(base_eligible)
                else:
                    for candidate in base_eligible:
                        candidate.eligible = False
                        candidate.reason = "preferred_zone_unavailable"
                    pool = []
            else:
                pool = base_eligible

            if not pool:
                self._reject_route_locked(key, evaluations)

            probe_pool = [
                candidate
                for candidate in pool
                if candidate.circuit.state is CircuitState.HALF_OPEN
            ]
            probe_mode = bool(probe_pool)
            selection_pool = probe_pool if probe_mode else pool
            scores = self._score_candidates_locked(pool, key)
            for candidate in pool:
                candidate.score = scores[candidate.node.worker_id]
            selected, sampled_workers = self._select_candidate_locked(
                selection_pool,
                scores,
                key,
            )
            selected_id = selected.node.worker_id
            selected_score = scores[selected_id]
            probe = selected.circuit.state is CircuitState.HALF_OPEN
            if probe:
                selected.circuit.probe_in_flight += 1
                self._half_open_probes += 1
            reason_parts = [self._policy.value]
            if zone_fallback:
                reason_parts.append("zone_fallback")
            if probe:
                reason_parts.append("half_open_probe")
            reason = ":".join(reason_parts)
            candidate_scores = MappingProxyType(
                {
                    worker_id: scores[worker_id]
                    for worker_id in sorted(scores)
                }
            )
            candidate_details = tuple(
                CandidateScore(
                    worker_id=candidate.node.worker_id,
                    score=scores.get(candidate.node.worker_id),
                    eligible=candidate.eligible,
                    selected=candidate.node.worker_id == selected_id,
                    reason=candidate.reason,
                    load_score=candidate.load_score,
                    running_tasks=candidate.node.running_tasks,
                    capacity=candidate.node.capacity,
                    circuit_state=candidate.circuit.state,
                    label_matches=candidate.label_matches,
                )
                for candidate in sorted(
                    evaluations,
                    key=lambda item: (
                        not item.eligible,
                        item.score if item.score is not None else math.inf,
                        item.node.worker_id,
                    ),
                )
            )
            self._total_routes += 1
            self._policy_routes[self._policy] += 1
            self._node_routes[selected_id] += 1
            self._last_routed_at[selected_id] = now
            self._routed_keys[key] = selected_id
            if zone_fallback:
                self._zone_fallbacks += 1
            decision = RoutingDecision(
                worker=selected.node,
                policy=self._policy,
                reason=reason,
                key=key,
                score=selected_score,
                candidate_scores=candidate_scores,
                candidates=candidate_details,
                sticky=self._policy in _HASH_POLICIES,
                zone_fallback=zone_fallback,
                probe=probe,
                sampled_workers=sampled_workers,
            )
            return decision

    def route_task(
        self,
        envelope: TaskEnvelope,
        constraints: RoutingConstraints | Mapping[str, object] | None = None,
    ) -> RoutingDecision:
        """Route a :class:`TaskEnvelope` using its tenant/workflow sticky key."""

        if not isinstance(envelope, TaskEnvelope):
            raise ExecutionValidationError(
                "envelope must be a TaskEnvelope",
                details={"field": "envelope", "value_type": type(envelope).__name__},
            )
        return self.route(envelope, constraints)

    def _reject_route_locked(
        self,
        key: str,
        evaluations: list[_WorkingCandidate],
    ) -> None:
        """Record a rejected route and raise a typed error."""

        self._rejected_routes += 1
        self._policy_rejected[self._policy] += 1
        reasons = {
            candidate.node.worker_id: candidate.reason
            for candidate in sorted(
                evaluations,
                key=lambda item: item.node.worker_id,
            )
        }
        raise NoEligibleWorkerError(
            key,
            policy=self._policy.value,
            reasons=reasons,
        )

    def _assign_hash_key(
        self,
        key: str,
        policy: RoutingPolicy,
        nodes: Mapping[str, WorkerNode],
        ring_snapshot: RingSnapshot,
    ) -> str | None:
        """Assign a key under an explicit topology snapshot for rebalancing."""

        eligible_ids = sorted(
            worker_id
            for worker_id, node in nodes.items()
            if node.healthy and node.running_tasks < node.capacity
        )
        if not eligible_ids:
            return None
        eligible_set = set(eligible_ids)
        if policy is RoutingPolicy.CONSISTENT_HASH:
            if ring_snapshot.total_virtual_nodes == 0:
                return None
            ring_order = ring_snapshot.get_nodes(key, len(ring_snapshot.node_weights))
            for worker_id in ring_order:
                if worker_id in eligible_set:
                    return worker_id
            return None
        scores = rendezvous_scores(
            key,
            {worker_id: 1.0 for worker_id in eligible_ids},
            algorithm=self._algorithm,
            domain=f"{self._hash_domain}.rebalance",
            seed=self._hash_seed,
        )
        return min(scores, key=lambda worker_id: (scores[worker_id], worker_id))

    def rebalance_plan(
        self,
        keys: Iterable[str] | None = None,
        *,
        policy: RoutingPolicy | str | None = None,
    ) -> RebalancePlan:
        """Build a movement plan for the most recent join/leave topology change.

        If ``keys`` is omitted, all keys routed through this router are used.
        Hash policies reconstruct prior ownership from the topology snapshot
        captured before the membership change, so even previously unrouted
        explicit keys receive an accurate old assignment.
        """

        target_policy = self._policy if policy is None else _coerce_policy(policy)
        with self._lock:
            if keys is None:
                key_list = list(dict.fromkeys(self._routed_keys))
            else:
                if isinstance(keys, (str, bytes)):
                    raise ExecutionValidationError(
                        "keys must be an iterable of key strings",
                        details={"field": "keys", "value_type": type(keys).__name__},
                    )
                key_list = list(
                    dict.fromkeys(
                        _validate_route_key(key, field_name="key") for key in keys
                    )
                )
            baseline = self._baseline
            current_nodes = dict(self._nodes)
            old_nodes = dict(baseline.nodes) if baseline is not None else current_nodes
            old_ring = baseline.ring if baseline is not None else self._ring.snapshot()
            current_ring = self._ring.snapshot()
            added = self._rebalance_added if baseline is not None else ()
            removed = self._rebalance_removed if baseline is not None else ()
            moves: list[RebalanceMove] = []
            for key in key_list:
                if target_policy in _HASH_POLICIES:
                    previous = self._assign_hash_key(key, target_policy, old_nodes, old_ring)
                    current = self._assign_hash_key(
                        key,
                        target_policy,
                        current_nodes,
                        current_ring,
                    )
                elif baseline is not None:
                    previous = baseline.routed_keys.get(key)
                    current = self._routed_keys.get(key)
                else:
                    previous = self._routed_keys.get(key)
                    current = previous
                if previous != current:
                    moves.append(
                        RebalanceMove(
                            key=key,
                            previous_worker=previous,
                            new_worker=current,
                        )
                    )
            estimated = self._estimate_movement_locked(
                target_policy,
                added,
                removed,
                old_nodes,
                current_nodes,
                old_ring,
                current_ring,
                baseline is not None,
            )
            sample_allowance = 1.0
            if key_list:
                sample_allowance = math.sqrt(
                    math.log(100.0) / (2.0 * len(key_list))
                )
            movement_bound = (
                min(1.0, estimated + sample_allowance)
                if (added or removed)
                else 0.0
            )
            self._rebalance_plans += 1
            return RebalancePlan(
                policy=target_policy,
                trigger=self._rebalance_trigger if baseline is not None else "none",
                added_workers=tuple(sorted(added)),
                removed_workers=tuple(sorted(removed)),
                keys_evaluated=len(key_list),
                moves=tuple(moves),
                estimated_movement_ratio=estimated,
                movement_bound=movement_bound,
                estimated_keys_moved=int(round(estimated * len(key_list))),
            )

    def _estimate_movement_locked(
        self,
        policy: RoutingPolicy,
        added: tuple[str, ...],
        removed: tuple[str, ...],
        old_nodes: Mapping[str, WorkerNode],
        current_nodes: Mapping[str, WorkerNode],
        old_ring: RingSnapshot,
        current_ring: RingSnapshot,
        has_baseline: bool,
    ) -> float:
        """Estimate expected remapping from ownership shares or node weights."""

        if not has_baseline or (not added and not removed):
            return 0.0
        if policy is RoutingPolicy.CONSISTENT_HASH:
            added_share = sum(current_ring.node_share(worker_id) for worker_id in added)
            removed_share = sum(old_ring.node_share(worker_id) for worker_id in removed)
            return min(1.0, added_share + removed_share)
        if policy is RoutingPolicy.RENDEZVOUS:
            added_fraction = len(added) / len(current_nodes) if current_nodes else 0.0
            removed_fraction = len(removed) / len(old_nodes) if old_nodes else 0.0
            return min(1.0, added_fraction + removed_fraction)
        return 1.0

    def stats(self, *, now: float | None = None) -> RouterStats:
        """Return thread-safe aggregate statistics by policy and node."""

        with self._lock:
            current = self._clock() if now is None else _coerce_timestamp(now)
            node_stats: dict[str, NodeRoutingStats] = {}
            open_circuits = 0
            half_open_circuits = 0
            for worker_id in sorted(self._nodes):
                node = self._nodes[worker_id]
                record = self._circuits[worker_id]
                self._refresh_circuit_locked(record, current)
                self._prune_recent_failures_locked(record, current)
                retry_after = 0.0
                if record.state is CircuitState.OPEN and record.open_until is not None:
                    retry_after = max(0.0, record.open_until - current)
                if record.state is CircuitState.OPEN:
                    open_circuits += 1
                elif record.state is CircuitState.HALF_OPEN:
                    half_open_circuits += 1
                node_stats[worker_id] = NodeRoutingStats(
                    worker_id=worker_id,
                    routes=self._node_routes[worker_id],
                    failures=self._node_failures[worker_id],
                    successes=self._node_successes[worker_id],
                    consecutive_failures=record.consecutive_failures,
                    recent_failures=len(record.recent_failures),
                    circuit_state=record.state,
                    retry_after=retry_after,
                    last_routed_at=self._last_routed_at[worker_id],
                    last_heartbeat_at=self._last_heartbeat_at.get(worker_id),
                )
            policy_stats = {
                member.value: PolicyRoutingStats(
                    policy=member,
                    routes=self._policy_routes[member],
                    rejected=self._policy_rejected[member],
                )
                for member in sorted(RoutingPolicy, key=lambda item: item.value)
            }
            routes_by_policy = {
                member.value: self._policy_routes[member]
                for member in sorted(RoutingPolicy, key=lambda item: item.value)
            }
            routes_by_worker = {
                worker_id: self._node_routes[worker_id]
                for worker_id in sorted(self._nodes)
            }
            return RouterStats(
                total_routes=self._total_routes,
                rejected_routes=self._rejected_routes,
                zone_fallbacks=self._zone_fallbacks,
                half_open_probes=self._half_open_probes,
                rebalance_plans=self._rebalance_plans,
                worker_count=len(self._nodes),
                healthy_worker_count=sum(
                    1 for node in self._nodes.values() if node.healthy
                ),
                open_circuits=open_circuits,
                half_open_circuits=half_open_circuits,
                routes_by_policy=MappingProxyType(routes_by_policy),
                routes_by_worker=MappingProxyType(routes_by_worker),
                policy_stats=MappingProxyType(policy_stats),
                node_stats=MappingProxyType(node_stats),
            )

    def node_stats(
        self,
        worker_id: str,
        *,
        now: float | None = None,
    ) -> NodeRoutingStats:
        """Return a single worker's current statistics."""

        normalized_id = _validate_identifier(worker_id, field_name="worker_id")
        stats = self.stats(now=now)
        node = stats.node_stats.get(normalized_id)
        if node is None:
            raise UnknownWorkerError(normalized_id, operation="stats")
        return node

    def policy_stats(self, policy: RoutingPolicy | str) -> PolicyRoutingStats:
        """Return route and rejection counts for one policy."""

        normalized = _coerce_policy(policy)
        return self.stats().policy_stats[normalized.value]


def _coerce_algorithm_name(algorithm: str) -> HashAlgorithm:
    """Normalize a hash algorithm string for the router's ring."""

    try:
        return HashAlgorithm(algorithm.strip().lower())
    except (AttributeError, ValueError) as exc:
        raise ExecutionValidationError(
            f"Unsupported hash algorithm {algorithm!r}",
            details={"field": "algorithm", "value": algorithm},
        ) from exc


def route_task(
    router: Router,
    envelope: TaskEnvelope,
    constraints: RoutingConstraints | Mapping[str, object] | None = None,
) -> RoutingDecision:
    """Module-level convenience wrapper around :meth:`Router.route_task`."""

    if not isinstance(router, Router):
        raise ExecutionValidationError(
            "router must be a Router instance",
            details={"value_type": type(router).__name__},
        )
    return router.route_task(envelope, constraints)


__all__ = [
    "CandidateScore",
    "DEFAULT_CPU_MEMORY_WEIGHT",
    "DEFAULT_FAILURE_COOLDOWN",
    "DEFAULT_FAILURE_PENALTY",
    "DEFAULT_FAILURE_THRESHOLD",
    "DEFAULT_HALF_OPEN_MAX_PROBES",
    "DEFAULT_HASH_DOMAIN",
    "DEFAULT_RECENT_FAILURE_WINDOW",
    "DEFAULT_WORKER_VERSION",
    "NodeRoutingStats",
    "PolicyRoutingStats",
    "RebalanceMove",
    "RebalancePlan",
    "Router",
    "RouterStats",
    "RoutingConstraints",
    "RoutingDecision",
    "RoutingPolicy",
    "WorkerNode",
    "route_task",
]

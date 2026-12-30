"""Standard-library tests for worker routing, sharding, and circuit breaking."""

from __future__ import annotations

import threading
import unittest
from collections import Counter
from collections.abc import Mapping
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

from flowforge.execution import (
    CandidateScore,
    CircuitState,
    DuplicateWorkerError,
    ExecutionValidationError,
    NoEligibleWorkerError,
    RebalancePlan,
    Router,
    RouterStats,
    RoutingConstraints,
    RoutingDecision,
    RoutingPolicy,
    TaskEnvelope,
    UnknownWorkerError,
    WorkerNode,
    new_envelope,
    route_task,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    """Thread-safe injectable monotonic clock."""

    def __init__(self, start: float = 0.0) -> None:
        self.current = start
        self._lock = threading.Lock()

    def monotonic(self) -> float:
        with self._lock:
            return self.current

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.current += seconds


class FakeDatetimeClock:
    """Injectable datetime clock used to verify clock protocol compatibility."""

    def __init__(self, current: datetime = NOW) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


def make_worker(worker_id: str, **overrides: object) -> WorkerNode:
    """Create a WorkerNode with compact test defaults."""

    values: dict[str, object] = {"worker_id": worker_id, "capacity": 4}
    values.update(overrides)
    return WorkerNode(**values)  # type: ignore[arg-type]


def make_envelope(
    tenant_id: str | None = "tenant-a",
    workflow_id: str = "workflow-a",
    run_id: str = "run-a",
    task_id: str = "task-a",
) -> TaskEnvelope:
    """Create a valid TaskEnvelope for routing tests."""

    return new_envelope(
        task_id=task_id,
        workflow_id=workflow_id,
        run_id=run_id,
        node_id="node-a",
        tenant_id=tenant_id,
        created_at=NOW,
    )


class WorkerNodeTests(unittest.TestCase):
    def test_defaults_and_derived_properties(self) -> None:
        node = WorkerNode("worker-a")
        self.assertEqual(node.capacity, 1)
        self.assertEqual(node.labels, {})
        self.assertIsNone(node.zone)
        self.assertEqual(node.version, "0.7.0")
        self.assertTrue(node.healthy)
        self.assertEqual(node.running_tasks, 0)
        self.assertEqual(node.running, 0)
        self.assertEqual(node.available_capacity, 1)
        self.assertEqual(node.load, 0.0)

    def test_worker_node_is_frozen(self) -> None:
        node = make_worker("worker-a")
        with self.assertRaises(FrozenInstanceError):
            node.capacity = 10  # type: ignore[misc]

    def test_labels_are_copied_and_immutable(self) -> None:
        labels = {"gpu": "a100"}
        node = make_worker("worker-a", labels=labels)
        labels["gpu"] = "h100"
        self.assertEqual(node.labels["gpu"], "a100")
        with self.assertRaises(TypeError):
            node.labels["gpu"] = "h100"  # type: ignore[index]

    def test_cpu_and_memory_hints_and_aliases(self) -> None:
        node = make_worker("worker-a", cpu_hint=0.75, mem_hint=2.5)
        self.assertEqual(node.cpu_load, 0.75)
        self.assertEqual(node.memory_load, 2.5)
        self.assertEqual(node.mem, 2.5)

    def test_available_capacity_is_clamped_at_zero(self) -> None:
        node = make_worker("worker-a", capacity=2, running_tasks=5)
        self.assertEqual(node.available_capacity, 0)
        self.assertEqual(node.load, 2.5)

    def test_worker_node_validates_fields(self) -> None:
        cases = [
            {"worker_id": ""},
            {"worker_id": "bad\nid"},
            {"worker_id": "a", "capacity": 0},
            {"worker_id": "a", "capacity": True},
            {"worker_id": "a", "labels": ["gpu"]},
            {"worker_id": "a", "labels": {"": "x"}},
            {"worker_id": "a", "labels": {"x": 1}},
            {"worker_id": "a", "zone": ""},
            {"worker_id": "a", "version": ""},
            {"worker_id": "a", "healthy": 1},
            {"worker_id": "a", "running_tasks": -1},
            {"worker_id": "a", "running_tasks": True},
            {"worker_id": "a", "cpu_hint": -0.1},
            {"worker_id": "a", "mem_hint": float("inf")},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    WorkerNode(**kwargs)  # type: ignore[arg-type]


class RoutingConstraintTests(unittest.TestCase):
    def test_default_constraints_are_empty_and_immutable(self) -> None:
        constraints = RoutingConstraints()
        self.assertEqual(dict(constraints.required_labels), {})
        self.assertEqual(dict(constraints.forbidden_labels), {})
        self.assertEqual(dict(constraints.preferred_labels), {})
        self.assertIsNone(constraints.preferred_zone)
        self.assertTrue(constraints.allow_zone_fallback)
        with self.assertRaises(FrozenInstanceError):
            constraints.preferred_zone = "z1"  # type: ignore[misc]

    def test_required_and_preferred_labels_are_copied_and_frozen(self) -> None:
        required = {"gpu": "a100"}
        preferred = {"tier": "gold"}
        constraints = RoutingConstraints(
            required_labels=required,
            preferred_labels=preferred,
        )
        required["gpu"] = "h100"
        self.assertEqual(constraints.required_labels["gpu"], "a100")
        with self.assertRaises(TypeError):
            constraints.required_labels["gpu"] = "h100"  # type: ignore[index]
        self.assertEqual(constraints.preferred_labels["tier"], "gold")

    def test_forbidden_labels_accept_mapping_list_wildcard_and_exact_value(self) -> None:
        mapping = RoutingConstraints(forbidden_labels={"gpu": "a100", "tainted": "*"})
        self.assertEqual(mapping.forbidden_labels["gpu"], "a100")
        self.assertEqual(mapping.forbidden_labels["tainted"], "*")
        listed = RoutingConstraints(forbidden_labels=["gpu", "maintenance"])
        self.assertEqual(set(listed.forbidden_labels), {"gpu", "maintenance"})
        self.assertTrue(all(value == "*" for value in listed.forbidden_labels.values()))
        single = RoutingConstraints(forbidden_labels="gpu")
        self.assertEqual(single.forbidden_labels["gpu"], "*")

    def test_constraint_mapping_aliases_are_coerced(self) -> None:
        constraints = RoutingConstraints(
            **{  # type: ignore[arg-type]
                "required_labels": {"gpu": "a100"},
            }
        )
        self.assertEqual(constraints.required_labels["gpu"], "a100")
        router = Router([make_worker("w1", labels={"gpu": "a100", "tier": "gold"})])
        decision = router.route(
            "key",
            {
                "required": {"gpu": "a100"},
                "forbidden": ["tainted"],
                "zone": "us-east",
                "affinity_labels": {"tier": "gold"},
                "zone_fallback": True,
            },
        )
        self.assertTrue(decision.zone_fallback)

    def test_constraint_validation_rejects_bad_values(self) -> None:
        cases = [
            lambda: RoutingConstraints(preferred_zone=""),
            lambda: RoutingConstraints(allow_zone_fallback="yes"),
            lambda: RoutingConstraints(required_labels=["gpu"]),
            lambda: RoutingConstraints(forbidden_labels=["gpu", "gpu"]),
            lambda: RoutingConstraints(forbidden_labels={"gpu": 1}),
            lambda: RoutingConstraints(preferred_labels={"x": 5}),
        ]
        for call in cases:
            with self.subTest(call=call):
                with self.assertRaises(ExecutionValidationError):
                    call()

    def test_route_rejects_unknown_or_invalid_constraints(self) -> None:
        router = Router([make_worker("w1")])
        with self.assertRaises(ExecutionValidationError):
            router.route("key", {"unknown": True})
        with self.assertRaises(ExecutionValidationError):
            router.route("key", ["gpu"])  # type: ignore[arg-type]


class RouterRegistrationTests(unittest.TestCase):
    def test_constructor_registers_workers_and_exposes_sorted_views(self) -> None:
        router = Router([make_worker("b"), make_worker("a")], policy="consistent_hash")
        self.assertEqual(len(router), 2)
        self.assertIn("a", router)
        self.assertEqual([node.worker_id for node in router.workers], ["a", "b"])
        self.assertIs(router.policy, RoutingPolicy.CONSISTENT_HASH)

    def test_register_duplicate_and_replace(self) -> None:
        router = Router()
        first = router.register(make_worker("w1", capacity=2))
        self.assertIs(first, router.get_worker("w1"))
        with self.assertRaises(DuplicateWorkerError):
            router.register(make_worker("w1", capacity=8))
        replaced = router.register(make_worker("w1", capacity=8), replace=True)
        self.assertEqual(replaced.capacity, 8)
        self.assertEqual(len(router), 1)

    def test_register_validates_node_and_replace_flag(self) -> None:
        router = Router()
        with self.assertRaises(ExecutionValidationError):
            router.register(object())  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            router.register(make_worker("w1"), replace=1)  # type: ignore[arg-type]

    def test_register_many_is_atomic_on_duplicates(self) -> None:
        router = Router([make_worker("existing")])
        with self.assertRaises(DuplicateWorkerError):
            router.register_many([make_worker("new"), make_worker("existing")])
        self.assertNotIn("new", router)
        nodes = router.register_many([make_worker("new-a"), make_worker("new-b")])
        self.assertEqual([node.worker_id for node in nodes], ["new-a", "new-b"])
        self.assertEqual(len(router), 3)
        self.assertEqual(router.register_many([]), ())
        with self.assertRaises(ExecutionValidationError):
            router.register_many("not-nodes")  # type: ignore[arg-type]

    def test_deregister_unknown_and_missing_ok(self) -> None:
        router = Router([make_worker("w1")])
        removed = router.deregister("w1")
        self.assertIsNotNone(removed)
        self.assertEqual(len(router), 0)
        with self.assertRaises(UnknownWorkerError):
            router.deregister("missing")
        self.assertIsNone(router.deregister("missing", missing_ok=True))
        with self.assertRaises(ExecutionValidationError):
            router.deregister("w1", missing_ok="yes")  # type: ignore[arg-type]

    def test_heartbeat_updates_fields_and_timestamp(self) -> None:
        clock = FakeClock(10.0)
        router = Router([make_worker("w1")], clock=clock)
        initial = router.node_stats("w1").last_heartbeat_at
        self.assertEqual(initial, 10.0)
        clock.advance(5.0)
        updated = router.heartbeat(
            "w1",
            healthy=False,
            running_tasks=2,
            capacity=8,
            labels={"gpu": "a100"},
            zone="z2",
            version="0.7.1",
            cpu_hint=0.4,
            mem_hint=0.6,
        )
        self.assertFalse(updated.healthy)
        self.assertEqual(updated.running_tasks, 2)
        self.assertEqual(updated.capacity, 8)
        self.assertEqual(updated.labels["gpu"], "a100")
        self.assertEqual(updated.zone, "z2")
        self.assertEqual(updated.version, "0.7.1")
        self.assertEqual(updated.cpu_hint, 0.4)
        self.assertEqual(updated.mem_hint, 0.6)
        self.assertEqual(router.node_stats("w1").last_heartbeat_at, 15.0)

    def test_heartbeat_aliases_zone_clearing_and_validation(self) -> None:
        router = Router([make_worker("w1", zone="z1")])
        updated = router.heartbeat_update("w1", zone=None)
        self.assertIsNone(updated.zone)
        updated = router.update_worker("w1", running_tasks=70, capacity=100)
        self.assertEqual(updated.capacity, 100)
        with self.assertRaises(UnknownWorkerError):
            router.heartbeat("missing")
        with self.assertRaises(ExecutionValidationError):
            router.heartbeat("w1", running_tasks=-1)

    def test_get_worker_unknown_raises_typed_error(self) -> None:
        with self.assertRaises(UnknownWorkerError) as context:
            Router().get_worker("missing")
        self.assertEqual(context.exception.code, "UNKNOWN_WORKER")

    def test_set_policy_normalizes_and_clears_rebalance_history(self) -> None:
        router = Router([make_worker("w1")])
        router.route("key")
        router.register(make_worker("w2"))
        self.assertNotEqual(router.rebalance_plan(keys=["key"]).trigger, "none")
        selected = router.set_policy("ROUND_ROBIN")
        self.assertIs(selected, RoutingPolicy.ROUND_ROBIN)
        self.assertEqual(router.rebalance_plan(keys=["key"]).trigger, "none")


class ConstraintRoutingTests(unittest.TestCase):
    def test_required_labels_filter_candidates(self) -> None:
        router = Router(
            [
                make_worker("w1", labels={"gpu": "a100", "region": "us"}),
                make_worker("w2", labels={"gpu": "h100", "region": "us"}),
            ],
            policy=RoutingPolicy.ROUND_ROBIN,
        )
        for _ in range(6):
            decision = router.route("key", {"required_labels": {"gpu": "a100"}})
            self.assertEqual(decision.worker_id, "w1")
        excluded = {item.worker_id: item.reason for item in decision.candidates if not item.eligible}
        self.assertEqual(excluded["w2"], "missing_required_label:gpu")

    def test_required_label_wildcard_only_requires_presence(self) -> None:
        router = Router(
            [make_worker("w1", labels={"gpu": "anything"}), make_worker("w2")],
            policy=RoutingPolicy.ROUND_ROBIN,
        )
        for _ in range(4):
            self.assertEqual(
                router.route("key", {"required_labels": {"gpu": "*"}}).worker_id,
                "w1",
            )

    def test_forbidden_labels_support_wildcard_and_exact_value(self) -> None:
        router = Router(
            [
                make_worker("w1", labels={"gpu": "a100", "tainted": "yes"}),
                make_worker("w2", labels={"gpu": "h100"}),
                make_worker("w3", labels={"gpu": "a100"}),
            ],
            policy=RoutingPolicy.ROUND_ROBIN,
        )
        for _ in range(3):
            decision = router.route(
                "key",
                {"forbidden_labels": {"gpu": "a100", "tainted": "*"}},
            )
            self.assertEqual(decision.worker_id, "w2")
        reasons = {item.worker_id: item.reason for item in decision.candidates}
        self.assertEqual(reasons["w1"], "forbidden_label:gpu")
        self.assertEqual(reasons["w3"], "forbidden_label:gpu")

    def test_preferred_zone_selects_zone_when_available(self) -> None:
        router = Router(
            [make_worker("w1", zone="us-east"), make_worker("w2", zone="eu-west")],
            policy=RoutingPolicy.LEAST_LOADED,
        )
        decision = router.route("key", {"preferred_zone": "eu-west"})
        self.assertEqual(decision.worker_id, "w2")
        self.assertFalse(decision.zone_fallback)
        self.assertFalse(decision.reason.endswith("zone_fallback"))
        self.assertEqual(decision.candidates[-1].reason, "not_preferred_zone")

    def test_zone_preference_falls_back_when_preferred_zone_unavailable(self) -> None:
        router = Router([make_worker("w1", zone="us-east")], policy=RoutingPolicy.LEAST_LOADED)
        decision = router.route("key", {"preferred_zone": "eu-west"})
        self.assertEqual(decision.worker_id, "w1")
        self.assertTrue(decision.zone_fallback)
        self.assertEqual(decision.reason, "least_loaded:zone_fallback")
        self.assertEqual(router.stats().zone_fallbacks, 1)

    def test_strict_zone_fallback_rejection_raises_no_eligible_error(self) -> None:
        router = Router([make_worker("w1", zone="us-east")])
        with self.assertRaises(NoEligibleWorkerError) as context:
            router.route(
                "key",
                {"preferred_zone": "eu-west", "allow_zone_fallback": False},
            )
        self.assertEqual(
            context.exception.reasons["w1"],
            "preferred_zone_unavailable",
        )

    def test_capacity_filter_excludes_full_workers(self) -> None:
        router = Router(
            [
                make_worker("w1", capacity=2, running_tasks=2),
                make_worker("w2", capacity=4, running_tasks=1),
            ],
            policy=RoutingPolicy.LEAST_LOADED,
        )
        decision = router.route("key")
        self.assertEqual(decision.worker_id, "w2")
        excluded = {item.worker_id: item.reason for item in decision.candidates if not item.eligible}
        self.assertEqual(excluded["w1"], "capacity_exhausted")

    def test_health_filter_excludes_unhealthy_workers(self) -> None:
        router = Router(
            [make_worker("w1", healthy=False), make_worker("w2")],
            policy=RoutingPolicy.ROUND_ROBIN,
        )
        for _ in range(4):
            decision = router.route("key")
            self.assertEqual(decision.worker_id, "w2")
        self.assertEqual(
            {item.worker_id: item.reason for item in decision.candidates}["w1"],
            "unhealthy",
        )

    def test_zone_preference_still_honors_health_and_labels(self) -> None:
        router = Router(
            [
                make_worker("w1", zone="us-east", labels={"gpu": "a100"}),
                make_worker("w2", zone="us-east", healthy=False, labels={"gpu": "a100"}),
                make_worker("w3", zone="us-east", labels={"gpu": "h100"}),
                make_worker("w4", zone="eu-west", labels={"gpu": "a100"}),
            ]
        )
        decision = router.route(
            "key",
            {
                "required_labels": {"gpu": "a100"},
                "preferred_zone": "us-east",
            },
        )
        self.assertEqual(decision.worker_id, "w1")
        self.assertFalse(decision.zone_fallback)

    def test_empty_router_raises_no_eligible_worker_error(self) -> None:
        with self.assertRaises(NoEligibleWorkerError) as context:
            Router().route("key")
        self.assertEqual(context.exception.key, "key")
        self.assertEqual(context.exception.reasons, {})
        self.assertEqual(context.exception.code, "NO_ELIGIBLE_WORKER")

    def test_all_filtered_error_contains_every_candidate_reason(self) -> None:
        router = Router(
            [
                make_worker("w1", healthy=False),
                make_worker("w2", capacity=1, running_tasks=1),
            ]
        )
        with self.assertRaises(NoEligibleWorkerError) as context:
            router.route("key")
        self.assertEqual(context.exception.reasons["w1"], "unhealthy")
        self.assertEqual(context.exception.reasons["w2"], "capacity_exhausted")
        self.assertEqual(router.stats().rejected_routes, 1)

    def test_route_validates_key_and_envelope_types(self) -> None:
        router = Router([make_worker("w1")])
        for invalid in ("", 123, object()):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ExecutionValidationError):
                    router.route(invalid)  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            router.route_task(object())  # type: ignore[arg-type]


class RoutingPolicyTests(unittest.TestCase):
    def test_consistent_hash_is_sticky_for_repeated_key(self) -> None:
        router = Router(
            [make_worker(f"w{index}") for index in range(5)],
            policy="consistent_hash",
        )
        first = router.route("stable-key")
        for _ in range(20):
            decision = router.route("stable-key")
            self.assertEqual(decision.worker_id, first.worker_id)
            self.assertTrue(decision.sticky)
            self.assertEqual(decision.reason, "consistent_hash")
            self.assertEqual(decision.key, "stable-key")

    def test_consistent_hash_envelope_is_sticky_by_tenant_and_workflow(self) -> None:
        router = Router(
            [make_worker(f"w{index}") for index in range(6)],
            policy=RoutingPolicy.CONSISTENT_HASH,
        )
        first = router.route_task(make_envelope(run_id="run-1"))
        second = router.route_task(make_envelope(run_id="run-2", task_id="task-b"))
        self.assertEqual(first.worker_id, second.worker_id)
        self.assertEqual(first.key, second.key)
        self.assertNotEqual(first.key, "workflow-a")

    def test_consistent_hash_changes_key_for_different_tenant_or_workflow(self) -> None:
        router = Router(
            [make_worker(f"w{index}") for index in range(6)],
            policy=RoutingPolicy.CONSISTENT_HASH,
        )
        assignments = {
            router.route_task(
                make_envelope(
                    tenant_id=f"tenant-{index}",
                    workflow_id=f"workflow-{index}",
                    run_id="run",
                )
            ).worker_id
            for index in range(100)
        }
        self.assertGreater(len(assignments), 1)

    def test_rendezvous_policy_is_sticky_and_uses_rendezvous_reason(self) -> None:
        router = Router(
            [make_worker(f"w{index}") for index in range(5)],
            policy=RoutingPolicy.RENDEZVOUS,
        )
        first = router.route("rendezvous-key")
        second = router.route("rendezvous-key")
        self.assertEqual(first.worker_id, second.worker_id)
        self.assertEqual(first.reason, "rendezvous")
        self.assertTrue(first.sticky)
        self.assertIn(first.worker_id, first.candidate_scores)

    def test_hash_policies_spread_keys_across_workers(self) -> None:
        for policy in (RoutingPolicy.CONSISTENT_HASH, RoutingPolicy.RENDEZVOUS):
            with self.subTest(policy=policy):
                router = Router(
                    [make_worker(f"w{index}") for index in range(4)],
                    policy=policy,
                )
                counts = Counter(router.route(f"spread-{index}").worker_id for index in range(1000))
                self.assertEqual(len(counts), 4)
                self.assertTrue(all(150 < count < 350 for count in counts.values()))

    def test_least_loaded_prefers_lower_utilization(self) -> None:
        router = Router(
            [
                make_worker("busy", capacity=4, running_tasks=3),
                make_worker("idle", capacity=4, running_tasks=0),
            ],
            policy=RoutingPolicy.LEAST_LOADED,
        )
        decision = router.route("key")
        self.assertEqual(decision.worker_id, "idle")
        self.assertEqual(decision.reason, "least_loaded")
        self.assertFalse(decision.sticky)
        self.assertLess(decision.candidate_scores["idle"], decision.candidate_scores["busy"])

    def test_recent_failures_add_load_penalty(self) -> None:
        clock = FakeClock()
        router = Router(
            [make_worker("w1"), make_worker("w2")],
            policy=RoutingPolicy.LEAST_LOADED,
            failure_threshold=5,
            failure_penalty=0.75,
            recent_failure_window=10.0,
            clock=clock,
        )
        router.record_failure("w1")
        decision = router.route("key")
        self.assertEqual(decision.worker_id, "w2")
        self.assertAlmostEqual(decision.candidate_scores["w1"], 0.75)

    def test_recent_failure_penalty_decays_after_window(self) -> None:
        clock = FakeClock()
        router = Router(
            [make_worker("w1"), make_worker("w2")],
            policy=RoutingPolicy.LEAST_LOADED,
            failure_threshold=5,
            failure_penalty=1.0,
            recent_failure_window=5.0,
            clock=clock,
        )
        router.record_failure("w1")
        self.assertEqual(router.route("key").worker_id, "w2")
        clock.advance(5.1)
        decision = router.route("key")
        self.assertEqual(decision.worker_id, "w1")
        self.assertEqual(decision.candidate_scores["w1"], 0.0)

    def test_cpu_and_memory_hints_influence_load_score(self) -> None:
        router = Router(
            [
                make_worker("w1", cpu_hint=0.9, mem_hint=0.9),
                make_worker("w2", cpu_hint=0.0, mem_hint=0.0),
            ],
            policy=RoutingPolicy.LEAST_LOADED,
            cpu_memory_weight=0.5,
        )
        decision = router.route("key")
        self.assertEqual(decision.worker_id, "w2")
        self.assertAlmostEqual(decision.candidate_scores["w1"], 0.45)
        self.assertAlmostEqual(decision.candidate_scores["w2"], 0.0)

    def test_equal_load_uses_lexicographic_worker_id_tie_break(self) -> None:
        router = Router(
            [make_worker("worker-z"), make_worker("worker-a"), make_worker("worker-m")],
            policy=RoutingPolicy.LEAST_LOADED,
        )
        for _ in range(5):
            self.assertEqual(router.route("key").worker_id, "worker-a")

    def test_round_robin_is_fair_and_deterministic(self) -> None:
        router = Router(
            [make_worker("c"), make_worker("a"), make_worker("b")],
            policy=RoutingPolicy.ROUND_ROBIN,
        )
        assigned = [router.route(f"key-{index}").worker_id for index in range(9)]
        self.assertEqual(assigned, ["a", "b", "c"] * 3)

    def test_round_robin_skips_unhealthy_workers_without_losing_fairness(self) -> None:
        router = Router(
            [
                make_worker("a"),
                make_worker("b", healthy=False),
                make_worker("c"),
            ],
            policy=RoutingPolicy.ROUND_ROBIN,
        )
        assigned = [router.route(f"key-{index}").worker_id for index in range(10)]
        self.assertEqual(assigned, ["a", "c"] * 5)

    def test_power_of_two_choices_selects_lower_load_of_sampled_pair(self) -> None:
        router = Router(
            [
                make_worker("w1", capacity=10, running_tasks=0),
                make_worker("w2", capacity=10, running_tasks=3),
                make_worker("w3", capacity=10, running_tasks=6),
            ],
            policy=RoutingPolicy.POWER_OF_TWO_CHOICES,
        )
        decision = router.route("p2c-key")
        self.assertEqual(len(decision.sampled_workers), 2)
        self.assertEqual(len(set(decision.sampled_workers)), 2)
        expected = min(
            decision.sampled_workers,
            key=lambda worker_id: (decision.candidate_scores[worker_id], worker_id),
        )
        self.assertEqual(decision.worker_id, expected)
        self.assertEqual(decision.reason, "power_of_two_choices")

    def test_power_of_two_choices_handles_single_candidate(self) -> None:
        router = Router(
            [make_worker("only")],
            policy=RoutingPolicy.POWER_OF_TWO_CHOICES,
        )
        decision = router.route("key")
        self.assertEqual(decision.worker_id, "only")
        self.assertEqual(decision.sampled_workers, ())

    def test_power_of_two_choices_distribution_is_balanced(self) -> None:
        router = Router(
            [make_worker(f"w{index}") for index in range(4)],
            policy=RoutingPolicy.POWER_OF_TWO_CHOICES,
        )
        counts = Counter(router.route(f"p2c-dist-{index}").worker_id for index in range(3000))
        for worker_id in ("w0", "w1", "w2", "w3"):
            self.assertAlmostEqual(counts[worker_id] / 3000, 0.25, delta=0.08)

    def test_label_affinity_prefers_more_matching_labels(self) -> None:
        router = Router(
            [
                make_worker("w1", labels={"gpu": "a100", "tier": "gold"}),
                make_worker("w2", labels={"gpu": "h100", "tier": "gold"}),
                make_worker("w3", labels={"gpu": "a100", "tier": "silver"}),
            ],
            policy=RoutingPolicy.LABEL_AFFINITY,
        )
        decision = router.route(
            "key",
            {"preferred_labels": {"gpu": "a100", "tier": "gold"}},
        )
        self.assertEqual(decision.worker_id, "w1")
        self.assertEqual(decision.reason, "label_affinity")
        self.assertEqual(decision.candidates[0].label_matches, 2)

    def test_label_affinity_uses_load_for_ties(self) -> None:
        router = Router(
            [
                make_worker("w1", labels={"gpu": "a100"}, capacity=4, running_tasks=3),
                make_worker("w2", labels={"gpu": "a100"}, capacity=4, running_tasks=0),
            ],
            policy=RoutingPolicy.LABEL_AFFINITY,
        )
        decision = router.route("key", {"preferred_labels": {"gpu": "a100"}})
        self.assertEqual(decision.worker_id, "w2")

    def test_label_affinity_without_preferences_falls_back_to_lowest_load(self) -> None:
        router = Router(
            [
                make_worker("w1", capacity=4, running_tasks=2),
                make_worker("w2", capacity=4, running_tasks=0),
            ],
            policy=RoutingPolicy.LABEL_AFFINITY,
        )
        self.assertEqual(router.route("key").worker_id, "w2")

    def test_policy_enum_accepts_case_insensitive_values(self) -> None:
        self.assertIs(Router(policy="POWER_OF_TWO_CHOICES").policy, RoutingPolicy.POWER_OF_TWO_CHOICES)
        with self.assertRaises(ExecutionValidationError):
            Router(policy="random")


class CircuitBreakerRoutingTests(unittest.TestCase):
    def test_consecutive_failures_open_circuit_and_exclude_worker(self) -> None:
        router = Router(
            [make_worker("w1"), make_worker("w2")],
            policy=RoutingPolicy.LEAST_LOADED,
            failure_threshold=3,
            failure_cooldown=10.0,
        )
        self.assertIs(router.record_failure("w1"), CircuitState.CLOSED)
        self.assertIs(router.record_failure("w1"), CircuitState.CLOSED)
        self.assertIs(router.record_failure("w1"), CircuitState.OPEN)
        decision = router.route("key")
        self.assertEqual(decision.worker_id, "w2")
        reasons = {item.worker_id: item.reason for item in decision.candidates}
        self.assertEqual(reasons["w1"], "circuit_open")

    def test_open_circuit_raises_when_no_other_worker_exists(self) -> None:
        router = Router(
            [make_worker("w1")],
            failure_threshold=1,
            failure_cooldown=5.0,
        )
        router.record_failure("w1")
        with self.assertRaises(NoEligibleWorkerError) as context:
            router.route("key")
        self.assertEqual(context.exception.reasons["w1"], "circuit_open")

    def test_fake_clock_cooldown_transitions_to_half_open_probe(self) -> None:
        clock = FakeClock(100.0)
        router = Router(
            [make_worker("w1"), make_worker("w2")],
            policy=RoutingPolicy.LEAST_LOADED,
            failure_threshold=1,
            failure_cooldown=10.0,
            clock=clock,
        )
        router.record_failure("w1")
        self.assertEqual(router.route("key").worker_id, "w2")
        self.assertEqual(router.retry_after("w1"), 10.0)
        clock.advance(9.9)
        self.assertEqual(router.route("key").worker_id, "w2")
        self.assertAlmostEqual(router.retry_after("w1"), 0.1)
        clock.advance(0.1)
        self.assertIs(router.circuit_state("w1"), CircuitState.HALF_OPEN)
        decision = router.route("key")
        self.assertEqual(decision.worker_id, "w1")
        self.assertTrue(decision.probe)
        self.assertEqual(decision.reason, "least_loaded:half_open_probe")
        self.assertEqual(router.stats().half_open_probes, 1)

    def test_half_open_probe_is_reserved_until_outcome_recorded(self) -> None:
        clock = FakeClock(0.0)
        router = Router(
            [make_worker("w1"), make_worker("w2")],
            failure_threshold=1,
            failure_cooldown=1.0,
            clock=clock,
        )
        router.record_failure("w1")
        clock.advance(1.0)
        probe = router.route("key")
        self.assertEqual(probe.worker_id, "w1")
        self.assertTrue(probe.probe)
        next_decision = router.route("key")
        self.assertEqual(next_decision.worker_id, "w2")
        excluded = {item.worker_id: item.reason for item in next_decision.candidates}
        self.assertEqual(excluded["w1"], "half_open_probe_in_flight")

    def test_success_closes_half_open_circuit_and_resets_failures(self) -> None:
        clock = FakeClock()
        router = Router(
            [make_worker("w1")],
            failure_threshold=1,
            failure_cooldown=2.0,
            clock=clock,
        )
        router.record_failure("w1")
        clock.advance(2.0)
        self.assertTrue(router.route("key").probe)
        self.assertIs(router.record_success("w1"), CircuitState.CLOSED)
        self.assertEqual(router.node_stats("w1").consecutive_failures, 0)
        self.assertIs(router.circuit_state("w1"), CircuitState.CLOSED)
        self.assertFalse(router.route("key").probe)

    def test_probe_failure_reopens_circuit_for_a_new_cooldown(self) -> None:
        clock = FakeClock(10.0)
        router = Router(
            [make_worker("w1")],
            failure_threshold=1,
            failure_cooldown=5.0,
            clock=clock,
        )
        router.record_failure("w1")
        clock.advance(5.0)
        router.route("key")
        clock.advance(1.0)
        self.assertIs(router.record_failure("w1"), CircuitState.OPEN)
        self.assertAlmostEqual(router.retry_after("w1"), 5.0)
        clock.advance(4.0)
        self.assertIs(router.circuit_state("w1"), CircuitState.OPEN)

    def test_failure_below_threshold_remains_closed(self) -> None:
        router = Router([make_worker("w1")], failure_threshold=3, failure_cooldown=10.0)
        router.record_failure("w1")
        router.record_failure("w1")
        self.assertIs(router.circuit_state("w1"), CircuitState.CLOSED)
        self.assertEqual(router.route("key").worker_id, "w1")

    def test_zero_cooldown_allows_immediate_half_open_probe(self) -> None:
        clock = FakeClock()
        router = Router(
            [make_worker("w1")],
            failure_threshold=1,
            failure_cooldown=0.0,
            clock=clock,
        )
        router.record_failure("w1")
        decision = router.route("key")
        self.assertEqual(decision.worker_id, "w1")
        self.assertTrue(decision.probe)

    def test_reset_circuit_clears_breaker_state(self) -> None:
        router = Router([make_worker("w1")], failure_threshold=1, failure_cooldown=100.0)
        router.record_failure("w1")
        self.assertIs(router.reset_circuit("w1"), CircuitState.CLOSED)
        self.assertEqual(router.node_stats("w1").consecutive_failures, 0)
        self.assertFalse(router.route("key").probe)

    def test_record_methods_reject_unknown_worker(self) -> None:
        router = Router()
        for operation in (router.record_success, router.record_failure, router.reset_circuit):
            with self.subTest(operation=operation):
                with self.assertRaises(UnknownWorkerError):
                    operation("missing")

    def test_stats_reports_open_and_half_open_circuits(self) -> None:
        clock = FakeClock()
        router = Router(
            [make_worker("w1")],
            failure_threshold=1,
            failure_cooldown=5.0,
            clock=clock,
        )
        router.record_failure("w1")
        stats = router.stats()
        self.assertEqual(stats.open_circuits, 1)
        self.assertEqual(stats.half_open_circuits, 0)
        self.assertEqual(stats.node_stats["w1"].retry_after, 5.0)
        clock.advance(5.0)
        stats = router.stats()
        self.assertEqual(stats.open_circuits, 0)
        self.assertEqual(stats.half_open_circuits, 1)

    def test_datetime_clock_is_supported_for_breakers(self) -> None:
        clock = FakeDatetimeClock(NOW)
        router = Router(
            [make_worker("w1")],
            failure_threshold=1,
            failure_cooldown=30.0,
            clock=clock,
        )
        router.record_failure("w1")
        self.assertIs(router.circuit_state("w1"), CircuitState.OPEN)
        clock.current = NOW + timedelta(seconds=30)
        self.assertIs(router.circuit_state("w1"), CircuitState.HALF_OPEN)


class DecisionStatsAndRebalanceTests(unittest.TestCase):
    def test_decision_exposes_reason_scores_worker_and_candidate_details(self) -> None:
        router = Router([make_worker("w1"), make_worker("w2", healthy=False)])
        decision = router.route("key")
        self.assertIsInstance(decision, RoutingDecision)
        self.assertEqual(decision.worker_id, "w1")
        self.assertEqual(decision.worker.worker_id, "w1")
        self.assertIs(decision.node, decision.worker)
        self.assertEqual(decision.policy, RoutingPolicy.LEAST_LOADED)
        self.assertEqual(decision.reason, "least_loaded")
        self.assertEqual(decision.score, decision.candidate_scores["w1"])
        self.assertEqual(decision.scores, decision.candidate_scores)
        self.assertTrue(all(isinstance(item, CandidateScore) for item in decision.candidates))
        selected = [item for item in decision.candidates if item.selected]
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0].worker_id, "w1")
        self.assertTrue(selected[0].eligible)
        self.assertEqual(selected[0].reason, "eligible")

    def test_candidate_explanations_include_excluded_workers(self) -> None:
        router = Router(
            [
                make_worker("full", capacity=1, running_tasks=1),
                make_worker("sick", healthy=False),
                make_worker("ok"),
            ]
        )
        decision = router.route("key")
        details = {item.worker_id: item for item in decision.candidates}
        self.assertFalse(details["full"].eligible)
        self.assertEqual(details["full"].reason, "capacity_exhausted")
        self.assertIsNone(details["full"].score)
        self.assertEqual(details["sick"].reason, "unhealthy")
        self.assertNotIn("full", decision.candidate_scores)
        self.assertNotIn("sick", decision.candidate_scores)
        self.assertIsInstance(decision.candidate_scores, Mapping)

    def test_stats_track_policy_and_node_routes(self) -> None:
        router = Router(
            [make_worker("w1"), make_worker("w2")],
            policy=RoutingPolicy.ROUND_ROBIN,
        )
        for index in range(6):
            router.route(f"key-{index}")
        stats = router.stats()
        self.assertIsInstance(stats, RouterStats)
        self.assertEqual(stats.total_routes, 6)
        self.assertEqual(stats.routes, 6)
        self.assertEqual(stats.rejected_routes, 0)
        self.assertEqual(stats.attempted_routes, 6)
        self.assertEqual(stats.routes_by_policy["round_robin"], 6)
        self.assertEqual(stats.routes_by_worker["w1"], 3)
        self.assertEqual(stats.routes_by_worker["w2"], 3)
        self.assertEqual(stats.policy_stats["round_robin"].routes, 6)
        self.assertEqual(router.node_stats("w1").routes, 3)
        self.assertEqual(router.policy_stats("round_robin").routes, 6)
        self.assertEqual(stats.worker_count, 2)
        self.assertEqual(stats.healthy_worker_count, 2)

    def test_stats_and_rejections_are_partitioned_by_policy(self) -> None:
        router = Router([make_worker("w1", healthy=False)])
        with self.assertRaises(NoEligibleWorkerError):
            router.route("key")
        stats = router.stats()
        self.assertEqual(stats.rejected_routes, 1)
        self.assertEqual(stats.policy_stats["least_loaded"].rejected, 1)
        router.heartbeat("w1", healthy=True)
        router.set_policy(RoutingPolicy.ROUND_ROBIN)
        router.route("key")
        stats = router.stats()
        self.assertEqual(stats.policy_stats["least_loaded"].rejected, 1)
        self.assertEqual(stats.policy_stats["round_robin"].routes, 1)
        self.assertEqual(stats.total_routes, 1)
        self.assertEqual(stats.attempted_routes, 2)

    def test_node_and_policy_stats_reject_unknown_targets(self) -> None:
        router = Router([make_worker("w1")])
        with self.assertRaises(UnknownWorkerError):
            router.node_stats("missing")
        with self.assertRaises(ExecutionValidationError):
            router.policy_stats("unknown")

    def test_rebalance_join_moves_only_keys_to_joined_worker(self) -> None:
        router = Router(
            [make_worker(f"n{index}") for index in range(4)],
            policy=RoutingPolicy.CONSISTENT_HASH,
        )
        keys = [f"balance-join-{index}" for index in range(3000)]
        before = {key: router.route(key).worker_id for key in keys}
        router.register(make_worker("n4"))
        plan = router.rebalance_plan()
        self.assertIsInstance(plan, RebalancePlan)
        self.assertEqual(plan.trigger, "join")
        self.assertEqual(plan.added_workers, ("n4",))
        self.assertEqual(plan.removed_workers, ())
        self.assertEqual(plan.keys_evaluated, len(keys))
        self.assertEqual(plan.keys_moved, len(plan.moves))
        self.assertEqual(plan.moved_keys, tuple(move.key for move in plan.moves))
        self.assertEqual(plan.unchanged_keys, len(keys) - plan.keys_moved)
        self.assertTrue(plan.moves)
        self.assertTrue(all(move.new_worker == "n4" for move in plan.moves))
        self.assertTrue(all(before[move.key] != move.new_worker for move in plan.moves))
        self.assertAlmostEqual(plan.estimated_movement_ratio, 0.2, delta=0.05)
        self.assertLess(plan.movement_bound, 0.35)
        self.assertLess(plan.movement_ratio, 0.35)
        self.assertEqual(plan.estimated_keys_moved, round(plan.estimated_movement_ratio * len(keys)))

    def test_rebalance_leave_moves_only_removed_worker_keys(self) -> None:
        router = Router(
            [make_worker(f"n{index}") for index in range(4)],
            policy=RoutingPolicy.CONSISTENT_HASH,
        )
        keys = [f"balance-leave-{index}" for index in range(2400)]
        before = {key: router.route(key).worker_id for key in keys}
        router.deregister("n1")
        plan = router.rebalance_plan()
        self.assertEqual(plan.trigger, "leave")
        self.assertEqual(plan.added_workers, ())
        self.assertEqual(plan.removed_workers, ("n1",))
        self.assertTrue(plan.moves)
        self.assertTrue(all(move.previous_worker == "n1" for move in plan.moves))
        self.assertTrue(all(move.new_worker != "n1" for move in plan.moves))
        self.assertTrue(all(before[move.key] == "n1" for move in plan.moves))
        self.assertLess(plan.movement_ratio, 0.35)
        self.assertLess(plan.movement_bound, 0.35)

    def test_rebalance_plan_accepts_explicit_previously_unrouted_keys(self) -> None:
        router = Router(
            [make_worker(f"n{index}") for index in range(4)],
            policy=RoutingPolicy.CONSISTENT_HASH,
        )
        router.register(make_worker("n4"))
        explicit_keys = [f"explicit-{index}" for index in range(250)]
        plan = router.rebalance_plan(explicit_keys)
        self.assertEqual(plan.keys_evaluated, 250)
        self.assertTrue(all(move.new_worker == "n4" for move in plan.moves))
        self.assertEqual(plan.estimated_keys_moved, round(plan.estimated_movement_ratio * 250))

    def test_rendezvous_rebalance_is_bounded_and_targets_joined_worker(self) -> None:
        router = Router(
            [make_worker(f"n{index}") for index in range(4)],
            policy=RoutingPolicy.RENDEZVOUS,
        )
        keys = [f"hrw-rebalance-{index}" for index in range(1500)]
        for key in keys:
            router.route(key)
        router.register(make_worker("n4"))
        plan = router.rebalance_plan()
        self.assertEqual(plan.policy, RoutingPolicy.RENDEZVOUS)
        self.assertAlmostEqual(plan.estimated_movement_ratio, 0.2, places=10)
        self.assertTrue(plan.moves)
        self.assertTrue(all(move.new_worker == "n4" for move in plan.moves))
        self.assertLess(plan.movement_ratio, 0.35)

    def test_non_hash_rebalance_reports_full_estimate_for_tracked_keys(self) -> None:
        router = Router(
            [make_worker(f"n{index}") for index in range(3)],
            policy=RoutingPolicy.ROUND_ROBIN,
        )
        for index in range(30):
            router.route(f"rr-key-{index}")
        router.register(make_worker("n3"))
        plan = router.rebalance_plan()
        self.assertEqual(plan.policy, RoutingPolicy.ROUND_ROBIN)
        self.assertEqual(plan.trigger, "join")
        self.assertEqual(plan.estimated_movement_ratio, 1.0)
        self.assertEqual(plan.movement_bound, 1.0)
        self.assertEqual(plan.keys_evaluated, 30)

    def test_rebalance_without_topology_change_has_no_moves(self) -> None:
        router = Router(
            [make_worker("n0"), make_worker("n1")],
            policy=RoutingPolicy.CONSISTENT_HASH,
        )
        router.route("key")
        plan = router.rebalance_plan()
        self.assertEqual(plan.trigger, "none")
        self.assertEqual(plan.keys_moved, 0)
        self.assertEqual(plan.estimated_movement_ratio, 0.0)
        self.assertEqual(plan.movement_bound, 0.0)
        self.assertTrue(plan.within_bound)

    def test_rebalance_validates_explicit_keys_and_records_stats(self) -> None:
        router = Router([make_worker("w1")])
        with self.assertRaises(ExecutionValidationError):
            router.rebalance_plan("not-a-key-list")
        with self.assertRaises(ExecutionValidationError):
            router.rebalance_plan([""])
        router.rebalance_plan([])
        self.assertEqual(router.stats().rebalance_plans, 1)

    def test_route_task_method_and_module_wrapper_reuse_envelope(self) -> None:
        router = Router([make_worker("w1")])
        envelope = make_envelope()
        method_decision = router.route_task(envelope)
        function_decision = route_task(router, envelope)
        self.assertEqual(method_decision.worker_id, "w1")
        self.assertEqual(function_decision.worker_id, "w1")
        self.assertEqual(method_decision.key, function_decision.key)
        self.assertTrue(method_decision.key.startswith("flowforge.routing.sticky:"))
        with self.assertRaises(ExecutionValidationError):
            route_task(object(), envelope)  # type: ignore[arg-type]

    def test_hash_stickiness_is_reproducible_across_router_instances(self) -> None:
        workers = [make_worker(f"w{index}") for index in range(5)]
        first = Router(workers, policy=RoutingPolicy.CONSISTENT_HASH)
        second = Router(list(reversed(workers)), policy=RoutingPolicy.CONSISTENT_HASH)
        for index in range(100):
            key = f"same-process-{index}"
            self.assertEqual(first.route(key).worker_id, second.route(key).worker_id)

    def test_router_validates_configuration(self) -> None:
        invalid_configs = [
            {"replicas": 0},
            {"algorithm": "md5"},
            {"hash_seed": -1},
            {"hash_domain": ""},
            {"failure_threshold": 0},
            {"failure_cooldown": -1.0},
            {"recent_failure_window": -1.0},
            {"failure_penalty": -1.0},
            {"half_open_max_probes": 0},
            {"cpu_memory_weight": -1.0},
            {"clock": object()},
        ]
        for kwargs in invalid_configs:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ExecutionValidationError):
                    Router(**kwargs)  # type: ignore[arg-type]

    def test_router_constructor_rejects_invalid_worker_collections(self) -> None:
        with self.assertRaises(ExecutionValidationError):
            Router("workers")  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            Router([object()])  # type: ignore[list-item]
        with self.assertRaises(DuplicateWorkerError):
            Router([make_worker("w1"), make_worker("w1")])

    def test_router_is_thread_safe_for_routes_heartbeats_and_stats(self) -> None:
        router = Router(
            [make_worker(f"w{index}", capacity=100) for index in range(4)],
            policy=RoutingPolicy.ROUND_ROBIN,
        )
        errors: list[BaseException] = []

        def router_worker(offset: int) -> None:
            try:
                for index in range(100):
                    decision = router.route(f"thread-{offset}-{index}")
                    self.assertIn(decision.worker_id, {"w0", "w1", "w2", "w3"})
            except BaseException as exc:  # pragma: no cover - assertion helper
                errors.append(exc)

        def heartbeat_worker() -> None:
            try:
                for index in range(100):
                    router.heartbeat(f"w{index % 4}", running_tasks=index % 10)
                    router.stats()
            except BaseException as exc:  # pragma: no cover - assertion helper
                errors.append(exc)

        threads = [
            threading.Thread(target=router_worker, args=(offset,))
            for offset in range(4)
        ]
        threads.append(threading.Thread(target=heartbeat_worker))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        stats = router.stats()
        self.assertEqual(stats.total_routes, 400)
        self.assertEqual(sum(stats.routes_by_worker.values()), 400)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

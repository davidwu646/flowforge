"""Standard-library tests for deterministic execution hashing primitives."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import threading
import unittest
from collections import Counter
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import MappingProxyType

from flowforge.execution import (
    DEFAULT_RING_REPLICAS,
    ConsistentHashRing,
    EmptyRingError,
    ExecutionValidationError,
    HashAlgorithm,
    RingSnapshot,
    RingStats,
    VirtualNode,
    blake2b_64,
    blake2b_hash64,
    derive_hash_key,
    derive_routing_key,
    jump_consistent_hash,
    jump_hash,
    rendezvous_hash,
    rendezvous_nodes,
    rendezvous_score,
    rendezvous_scores,
    sha256_64,
    sha256_hash64,
    stable_hash,
    stable_hash64,
    weighted_rendezvous_hash,
)


class StableHashTests(unittest.TestCase):
    def test_sha256_hash64_is_deterministic_and_unsigned(self) -> None:
        first = sha256_hash64("tenant/workflow/run")
        second = sha256_hash64("tenant/workflow/run")
        self.assertEqual(first, second)
        self.assertIsInstance(first, int)
        self.assertGreaterEqual(first, 0)
        self.assertLess(first, 1 << 64)

    def test_sha256_hash64_uses_stable_domain_and_seed_framing(self) -> None:
        message = (0).to_bytes(4, "big") + (0).to_bytes(8, "big") + b"abc"
        expected = int.from_bytes(hashlib.sha256(message).digest()[:8], "big")
        self.assertEqual(sha256_hash64("abc"), expected)

    def test_blake2b_hash64_is_deterministic_and_differs_from_sha256(self) -> None:
        first = blake2b_hash64("stable-key")
        self.assertEqual(first, blake2b_hash64("stable-key"))
        self.assertNotEqual(first, sha256_hash64("stable-key"))
        self.assertGreaterEqual(first, 0)
        self.assertLess(first, 1 << 64)

    def test_bytes_and_text_keys_produce_identical_hashes(self) -> None:
        self.assertEqual(sha256_hash64("caf\u00e9"), sha256_hash64("caf\u00e9".encode()))
        self.assertEqual(blake2b_hash64(b"raw-bytes"), blake2b_hash64("raw-bytes"))

    def test_domain_and_seed_change_hash_outputs(self) -> None:
        base = sha256_hash64("key", domain="alpha", seed=1)
        self.assertNotEqual(base, sha256_hash64("key", domain="beta", seed=1))
        self.assertNotEqual(base, sha256_hash64("key", domain="alpha", seed=2))
        self.assertEqual(base, sha256_hash64("key", domain=b"alpha", seed=1))

    def test_stable_hash64_dispatches_algorithms(self) -> None:
        self.assertEqual(
            stable_hash64("key", algorithm="sha256"),
            sha256_hash64("key"),
        )
        self.assertEqual(
            stable_hash64("key", algorithm="BLAKE2B"),
            blake2b_hash64("key"),
        )
        self.assertEqual(stable_hash64("key", algorithm=HashAlgorithm.BLAKE2B), blake2b_hash64("key"))

    def test_hash_functions_validate_keys_algorithms_seeds_and_domains(self) -> None:
        invalid_calls = [
            lambda: sha256_hash64(""),
            lambda: sha256_hash64(b""),
            lambda: sha256_hash64(123),  # type: ignore[arg-type]
            lambda: sha256_hash64("key", seed=-1),
            lambda: sha256_hash64("key", seed=True),
            lambda: sha256_hash64("key", seed=1 << 64),
            lambda: sha256_hash64("key", domain="bad\x00domain"),
            lambda: stable_hash64("key", algorithm="md5"),
            lambda: stable_hash64("key", algorithm=123),  # type: ignore[arg-type]
        ]
        for call in invalid_calls:
            with self.subTest(call=call):
                with self.assertRaises(ExecutionValidationError):
                    call()

    def test_hash_aliases_match_primary_functions(self) -> None:
        self.assertIs(sha256_64, sha256_hash64)
        self.assertIs(blake2b_64, blake2b_hash64)
        self.assertIs(stable_hash, stable_hash64)
        self.assertIs(jump_hash, jump_consistent_hash)
        self.assertIs(weighted_rendezvous_hash, rendezvous_hash)

    def test_derive_hash_key_is_deterministic_and_domain_separated(self) -> None:
        base = derive_hash_key("tenant-a", "workflow-a", "run-a")
        self.assertEqual(base, derive_hash_key("tenant-a", "workflow-a", "run-a"))
        self.assertEqual(base, derive_routing_key("tenant-a", "workflow-a", "run-a"))
        self.assertIn("flowforge.routing:", base)
        variants = {
            derive_hash_key("tenant-b", "workflow-a", "run-a"),
            derive_hash_key("tenant-a", "workflow-b", "run-a"),
            derive_hash_key("tenant-a", "workflow-a", "run-b"),
            derive_hash_key("tenant-a", "workflow-a", "run-a", node_id="node-1"),
            derive_hash_key("tenant-a", "workflow-a", "run-a", domain="other.domain"),
            derive_hash_key(None, "workflow-a", "run-a"),
        }
        self.assertEqual(len(variants), 6)
        self.assertNotIn(base, variants)

    def test_derive_hash_key_accepts_none_tenant_and_run(self) -> None:
        key = derive_hash_key(None, "workflow-only")
        self.assertEqual(key, derive_hash_key(None, "workflow-only", None))
        self.assertEqual(len(key.split(":", 1)[1]), 64)

    def test_derive_hash_key_validates_identity_fields(self) -> None:
        invalid_calls = [
            lambda: derive_hash_key("", "workflow"),
            lambda: derive_hash_key("tenant", ""),
            lambda: derive_hash_key(None, "workflow", ""),
            lambda: derive_hash_key(None, "workflow", "run", domain=""),
            lambda: derive_hash_key(None, "workflow", "run", node_id="bad\nnode"),
        ]
        for call in invalid_calls:
            with self.subTest(call=call):
                with self.assertRaises(ExecutionValidationError):
                    call()


class JumpConsistentHashTests(unittest.TestCase):
    def test_zero_buckets_returns_minus_one_and_one_bucket_returns_zero(self) -> None:
        self.assertEqual(jump_consistent_hash("key", 0), -1)
        for index in range(50):
            self.assertEqual(jump_consistent_hash(f"key-{index}", 1), 0)

    def test_jump_hash_is_deterministic_and_in_range(self) -> None:
        for key in ("a", "b", "c", "run-1", "caf\u00e9"):
            first = jump_consistent_hash(key, 17)
            self.assertEqual(first, jump_consistent_hash(key, 17))
            self.assertGreaterEqual(first, 0)
            self.assertLess(first, 17)

    def test_jump_hash_has_monotonic_bucket_property(self) -> None:
        previous_counts = 1
        for buckets in range(2, 12):
            for index in range(200):
                key = f"monotonic-{index}"
                old_bucket = jump_consistent_hash(key, previous_counts)
                if old_bucket == -1:
                    old_bucket = 0
                new_bucket = jump_consistent_hash(key, buckets)
                self.assertTrue(new_bucket == old_bucket or new_bucket == buckets - 1)
            previous_counts = buckets

    def test_jump_hash_distribution_is_approximately_uniform(self) -> None:
        buckets = 8
        counts = Counter(
            jump_consistent_hash(f"jump-{index}", buckets) for index in range(12000)
        )
        self.assertEqual(set(counts), set(range(buckets)))
        for bucket in range(buckets):
            self.assertAlmostEqual(counts[bucket] / 12000, 1 / buckets, delta=0.025)

    def test_jump_hash_algorithm_domain_and_seed_variants(self) -> None:
        sha = jump_consistent_hash("key", 100, algorithm="sha256")
        blake = jump_consistent_hash("key", 100, algorithm="blake2b")
        other_domain = jump_consistent_hash("key", 100, domain="other")
        other_seed = jump_consistent_hash("key", 100, seed=7)
        self.assertEqual(sha, jump_consistent_hash("key", 100))
        self.assertTrue({sha, blake, other_domain, other_seed}.__len__() >= 2)

    def test_jump_hash_validates_inputs(self) -> None:
        for count in (-1, True, 1.5, "8"):
            with self.subTest(count=count):
                with self.assertRaises(ExecutionValidationError):
                    jump_consistent_hash("key", count)  # type: ignore[arg-type]
        with self.assertRaises(ExecutionValidationError):
            jump_consistent_hash("", 8)


class RendezvousHashTests(unittest.TestCase):
    def test_rendezvous_scores_are_deterministic_and_order_independent(self) -> None:
        weights = {"a": 1.0, "b": 2.0, "c": 0.5}
        forward = rendezvous_scores("key", weights)
        reverse = rendezvous_scores("key", dict(reversed(list(weights.items()))))
        self.assertEqual(forward, reverse)
        self.assertEqual(list(forward), ["a", "b", "c"])
        self.assertTrue(all(value > 0 for value in forward.values()))

    def test_rendezvous_hash_returns_minimum_score_node(self) -> None:
        nodes = {"a": 1.0, "b": 3.0, "c": 2.0}
        scores = rendezvous_scores("workflow-key", nodes)
        expected = min(scores, key=lambda node: (scores[node], node))
        self.assertEqual(rendezvous_hash("workflow-key", nodes), expected)
        self.assertEqual(
            rendezvous_nodes("workflow-key", nodes),
            sorted(scores, key=lambda node: (scores[node], node)),
        )

    def test_weighted_rendezvous_distribution_matches_weights(self) -> None:
        nodes = {"light": 1.0, "medium": 3.0, "heavy": 6.0}
        counts = Counter(rendezvous_hash(f"key-{index}", nodes) for index in range(6000))
        self.assertAlmostEqual(counts["light"] / 6000, 0.10, delta=0.03)
        self.assertAlmostEqual(counts["medium"] / 6000, 0.30, delta=0.04)
        self.assertAlmostEqual(counts["heavy"] / 6000, 0.60, delta=0.04)

    def test_rendezvous_nodes_returns_distinct_ordered_replicas(self) -> None:
        ranked = rendezvous_nodes("key", ["a", "b", "c", "d"], count=3)
        self.assertEqual(len(ranked), 3)
        self.assertEqual(len(set(ranked)), 3)
        self.assertEqual(ranked, rendezvous_nodes("key", ["d", "c", "b", "a"], count=3))

    def test_rendezvous_weights_override_and_pair_specs(self) -> None:
        pairs = rendezvous_hash("key", [("a", 1.0), ("b", 2.0)])
        self.assertIn(pairs, {"a", "b"})
        overridden = rendezvous_scores("key", ["a", "b"], weights={"b": 50.0})
        self.assertLess(overridden["b"], overridden["a"])

    def test_rendezvous_single_node_score_matches_hash(self) -> None:
        score = rendezvous_score("key", "worker", weight=2.5)
        self.assertEqual(score, rendezvous_scores("key", {"worker": 2.5})["worker"])
        self.assertGreater(score, 0.0)

    def test_rendezvous_empty_nodes_raise_empty_ring_error(self) -> None:
        with self.assertRaises(EmptyRingError):
            rendezvous_hash("key", {})
        with self.assertRaises(EmptyRingError):
            rendezvous_nodes("key", [])

    def test_rendezvous_validates_nodes_weights_and_counts(self) -> None:
        invalid_calls = [
            lambda: rendezvous_hash("key", {"a": 0}),
            lambda: rendezvous_hash("key", {"a": -1}),
            lambda: rendezvous_hash("key", {"a": float("inf")}),
            lambda: rendezvous_hash("key", {"": 1.0}),
            lambda: rendezvous_hash("key", ["a", "a"]),
            lambda: rendezvous_scores("key", ["a"], weights={"missing": 1.0}),
            lambda: rendezvous_nodes("key", ["a"], count=0),
            lambda: rendezvous_score("key", "a", weight=0),
        ]
        for call in invalid_calls:
            with self.subTest(call=call):
                with self.assertRaises(ExecutionValidationError):
                    call()


class ConsistentHashRingTests(unittest.TestCase):
    def test_new_ring_is_empty_and_has_default_replicas(self) -> None:
        ring = ConsistentHashRing()
        self.assertEqual(len(ring), 0)
        self.assertEqual(ring.replicas, DEFAULT_RING_REPLICAS)
        self.assertEqual(ring.algorithm, HashAlgorithm.SHA256)
        self.assertEqual(ring.virtual_node_count, 0)
        stats = ring.stats()
        self.assertIsInstance(stats, RingStats)
        self.assertEqual(stats.node_count, 0)
        self.assertEqual(dict(stats.node_shares), {})

    def test_add_remove_and_contains_node(self) -> None:
        ring = ConsistentHashRing(replicas=16)
        ring.add_node("alpha")
        ring.add_node("beta", weight=2.0)
        self.assertEqual(len(ring), 2)
        self.assertIn("alpha", ring)
        self.assertEqual(ring.node_ids, ("alpha", "beta"))
        self.assertTrue(ring.remove_node("alpha"))
        self.assertFalse(ring.remove_node("alpha"))
        self.assertNotIn("alpha", ring)
        self.assertEqual(len(ring), 1)

    def test_empty_ring_lookups_raise_typed_error(self) -> None:
        ring = ConsistentHashRing()
        with self.assertRaises(EmptyRingError) as node_error:
            ring.get_node("key")
        self.assertEqual(node_error.exception.code, "EMPTY_HASH_RING")
        with self.assertRaises(EmptyRingError):
            ring.get_nodes("key", 2)

    def test_ring_assignment_is_deterministic_and_insertion_order_independent(self) -> None:
        forward = ConsistentHashRing(["a", "b", "c", "d"], replicas=64)
        reverse = ConsistentHashRing(["d", "c", "b", "a"], replicas=64)
        for index in range(300):
            key = f"deterministic-{index}"
            self.assertEqual(forward.get_node(key), reverse.get_node(key))
            self.assertEqual(forward.get_node(key), forward.get_node(key))

    def test_get_nodes_returns_distinct_nodes_and_caps_at_node_count(self) -> None:
        ring = ConsistentHashRing(["a", "b", "c"], replicas=20)
        ordered = ring.get_nodes("key", 2)
        self.assertEqual(len(ordered), 2)
        self.assertEqual(len(set(ordered)), 2)
        self.assertEqual(ordered[0], ring.get_node("key"))
        all_nodes = ring.get_nodes("key", 10)
        self.assertEqual(len(all_nodes), 3)
        self.assertEqual(set(all_nodes), {"a", "b", "c"})

    def test_ring_validates_nodes_weights_replicas_and_counts(self) -> None:
        invalid_calls = [
            lambda: ConsistentHashRing(replicas=0),
            lambda: ConsistentHashRing(replicas=True),
            lambda: ConsistentHashRing({"a": 0.0}),
            lambda: ConsistentHashRing({"a": float("nan")}),
            lambda: ConsistentHashRing(["a", "a"]),
            lambda: ConsistentHashRing({"": 1.0}),
            lambda: ConsistentHashRing().add_node("a", weight=-1),
            lambda: ConsistentHashRing().add_node("a", replicas=0),
            lambda: ConsistentHashRing(["a"]).get_nodes("key", 0),
            lambda: ConsistentHashRing(["a"]).get_nodes("key", True),
        ]
        for call in invalid_calls:
            with self.subTest(call=call):
                with self.assertRaises(ExecutionValidationError):
                    call()

    def test_readding_node_updates_weight_without_duplicates(self) -> None:
        ring = ConsistentHashRing(["a"], replicas=10)
        self.assertEqual(ring.node_weights["a"], 1.0)
        self.assertEqual(ring.virtual_node_count, 10)
        ring.add_node("a", weight=3.0)
        self.assertEqual(len(ring), 1)
        self.assertEqual(ring.node_weights["a"], 3.0)
        self.assertEqual(ring.virtual_node_count, 30)
        self.assertAlmostEqual(ring.node_share("a"), 1.0)

    def test_explicit_replicas_override_weight_derived_count(self) -> None:
        ring = ConsistentHashRing(replicas=100)
        ring.add_node("a", weight=2.0, replicas=7)
        self.assertEqual(ring.virtual_node_count, 7)
        self.assertEqual(ring.stats().node_weights["a"], 2.0)

    def test_ring_stats_shares_sum_to_one(self) -> None:
        ring = ConsistentHashRing({"a": 1.0, "b": 2.0, "c": 3.0}, replicas=100)
        stats = ring.stats()
        self.assertIsInstance(stats, RingStats)
        self.assertAlmostEqual(sum(stats.node_shares.values()), 1.0, places=10)
        self.assertAlmostEqual(sum(ring.node_share_estimates.values()), 1.0, places=10)
        self.assertAlmostEqual(stats.node_share("a"), ring.node_share("a"))
        self.assertEqual(ring.node_share("missing"), 0.0)

    def test_weighted_ring_shares_reflect_weights(self) -> None:
        ring = ConsistentHashRing({"a": 1.0, "b": 3.0}, replicas=250)
        shares = ring.stats().node_shares
        self.assertAlmostEqual(shares["b"], 0.75, delta=0.06)
        self.assertAlmostEqual(shares["a"], 0.25, delta=0.06)

    def test_weighted_ring_key_distribution_reflects_weights(self) -> None:
        ring = ConsistentHashRing({"a": 1.0, "b": 3.0}, replicas=160)
        counts = Counter(ring.get_node(f"weighted-{index}") for index in range(10000))
        self.assertAlmostEqual(counts["a"] / 10000, 0.25, delta=0.04)
        self.assertAlmostEqual(counts["b"] / 10000, 0.75, delta=0.04)

    def test_adding_node_moves_only_keys_to_new_node_with_bounded_share(self) -> None:
        ring = ConsistentHashRing(["n0", "n1", "n2", "n3"], replicas=120)
        keys = [f"add-move-{index}" for index in range(4000)]
        before = {key: ring.get_node(key) for key in keys}
        ring.add_node("n4")
        after = {key: ring.get_node(key) for key in keys}
        moved = [key for key in keys if before[key] != after[key]]
        self.assertTrue(moved)
        self.assertTrue(all(after[key] == "n4" for key in moved))
        self.assertLess(len(moved) / len(keys), 0.35)

    def test_removing_node_moves_only_keys_owned_by_removed_node(self) -> None:
        ring = ConsistentHashRing(["n0", "n1", "n2", "n3"], replicas=120)
        keys = [f"remove-move-{index}" for index in range(4000)]
        before = {key: ring.get_node(key) for key in keys}
        ring.remove_node("n1")
        after = {key: ring.get_node(key) for key in keys}
        moved = [key for key in keys if before[key] != after[key]]
        self.assertTrue(moved)
        self.assertTrue(all(before[key] == "n1" for key in moved))
        self.assertTrue(all(after[key] != "n1" for key in moved))
        self.assertLess(len(moved) / len(keys), 0.35)

    def test_snapshot_has_ring_metadata_and_is_independent_of_later_changes(self) -> None:
        ring = ConsistentHashRing(["a", "b"], replicas=40)
        snapshot = ring.snapshot()
        self.assertIsInstance(snapshot, RingSnapshot)
        self.assertEqual(snapshot.total_virtual_nodes, 80)
        self.assertEqual(snapshot.replicas, 40)
        self.assertEqual(snapshot.algorithm, HashAlgorithm.SHA256)
        self.assertIsInstance(snapshot.virtual_nodes[0], VirtualNode)
        original = snapshot.get_node("stable-key")
        ring.remove_node("a")
        ring.add_node("c")
        self.assertEqual(snapshot.get_node("stable-key"), original)
        self.assertEqual(snapshot.ring, snapshot.virtual_nodes)
        self.assertIsInstance(snapshot.nodes, MappingProxyType)

    def test_snapshot_lookup_matches_live_ring(self) -> None:
        ring = ConsistentHashRing(["a", "b", "c"], replicas=32)
        snapshot = ring.snapshot()
        for index in range(100):
            key = f"snapshot-{index}"
            self.assertEqual(snapshot.get_node(key), ring.get_node(key))
        self.assertEqual(snapshot.get_nodes("snapshot-1", 2), ring.get_nodes("snapshot-1", 2))
        self.assertEqual(snapshot.positions, ring.positions)

    def test_blake2b_ring_and_seed_variant_are_deterministic(self) -> None:
        first = ConsistentHashRing(["a", "b", "c"], replicas=32, algorithm="blake2b", seed=4)
        second = ConsistentHashRing(["c", "b", "a"], replicas=32, algorithm=HashAlgorithm.BLAKE2B, seed=4)
        default = ConsistentHashRing(["a", "b", "c"], replicas=32)
        self.assertEqual([first.get_node(f"k-{i}") for i in range(50)], [second.get_node(f"k-{i}") for i in range(50)])
        self.assertNotEqual([first.get_node(f"k-{i}") for i in range(50)], [default.get_node(f"k-{i}") for i in range(50)])

    def test_clear_empties_ring(self) -> None:
        ring = ConsistentHashRing(["a", "b"], replicas=8)
        ring.clear()
        self.assertEqual(len(ring), 0)
        self.assertEqual(ring.virtual_node_count, 0)
        with self.assertRaises(EmptyRingError):
            ring.get_node("key")

    def test_ring_supports_concurrent_reads_writes_and_snapshots(self) -> None:
        ring = ConsistentHashRing(["a", "b"], replicas=30)
        errors: list[BaseException] = []

        def reader() -> None:
            try:
                for index in range(300):
                    ring.get_node(f"concurrent-{index}")
                    ring.get_nodes(f"concurrent-{index}", 2)
                    ring.snapshot()
            except BaseException as exc:  # pragma: no cover - assertion helper
                errors.append(exc)

        def writer() -> None:
            try:
                for index in range(40):
                    ring.add_node(f"dynamic-{index % 4}")
                    if index % 3 == 0:
                        ring.remove_node(f"dynamic-{index % 4}")
            except BaseException as exc:  # pragma: no cover - assertion helper
                errors.append(exc)

        threads = [threading.Thread(target=reader) for _ in range(3)] + [threading.Thread(target=writer)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def test_virtual_node_is_frozen(self) -> None:
        snapshot = ConsistentHashRing(["a"], replicas=2).snapshot()
        virtual = snapshot.virtual_nodes[0]
        with self.assertRaises(FrozenInstanceError):
            virtual.position = 1  # type: ignore[misc]

    def test_cross_process_determinism_ignores_pythonhashseed(self) -> None:
        root = Path(__file__).resolve().parents[1]
        script = (
            "from flowforge.execution import ConsistentHashRing, derive_hash_key, "
            "jump_consistent_hash, rendezvous_nodes; "
            "ring=ConsistentHashRing(['a','b','c','d'], replicas=64); "
            "print([ring.get_node(f'k{i}') for i in range(20)]); "
            "print(rendezvous_nodes('k1', {'a':1,'b':2,'c':3})); "
            "print(jump_consistent_hash('k1', 13)); "
            "print(derive_hash_key('t','w','r'))"
        )
        outputs: list[str] = []
        for hash_seed in ("1", "987654"):
            env = os.environ.copy()
            env["PYTHONHASHSEED"] = hash_seed
            env["PYTHONPATH"] = str(root / "src")
            completed = subprocess.run(
                [sys.executable, "-c", script],
                cwd=root,
                env=env,
                check=True,
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            outputs.append(completed.stdout)
        self.assertEqual(outputs[0], outputs[1])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

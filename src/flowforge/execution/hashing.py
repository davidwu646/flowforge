"""Deterministic hashing and sharding primitives for distributed routing.

The helpers in this module never depend on Python's randomized ``hash()``
implementation, process-local hash seeds, or iteration order of unordered
collections.  All positions and rankings are derived from explicit byte
encodings with SHA-256 or BLAKE2b, so assignments remain stable across
processes and hosts.
"""

from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_left
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from threading import RLock
from types import MappingProxyType
from typing import Final, TypeAlias

from .errors import EmptyRingError, ExecutionValidationError

DEFAULT_RING_REPLICAS: Final[int] = 160
_UINT64_MASK: Final[int] = (1 << 64) - 1
_TWO_POW_64: Final[float] = float(1 << 64)
_TOP53_DENOMINATOR: Final[float] = float(1 << 53)
_JUMP_MULTIPLIER: Final[int] = 2862933555777941757
_RING_VNODE_DOMAIN: Final[bytes] = b"flowforge.consistent-ring.vnode.v1"
_RING_LOOKUP_DOMAIN: Final[bytes] = b"flowforge.consistent-ring.lookup.v1"
_DEFAULT_KEY_DERIVATION_DOMAIN: Final[str] = "flowforge.routing"

HashKey: TypeAlias = str | bytes
NodeWeights: TypeAlias = Mapping[str, float] | Iterable[str | tuple[str, float]]


class HashAlgorithm(StrEnum):
    """Stable digest algorithms supported by the hashing primitives."""

    SHA256 = "sha256"
    BLAKE2B = "blake2b"


def _coerce_algorithm(algorithm: HashAlgorithm | str) -> HashAlgorithm:
    """Validate and normalize a hash algorithm name."""

    if isinstance(algorithm, HashAlgorithm):
        return algorithm
    if not isinstance(algorithm, str):
        raise ExecutionValidationError(
            "algorithm must be 'sha256' or 'blake2b'",
            details={"field": "algorithm", "value_type": type(algorithm).__name__},
        )
    try:
        return HashAlgorithm(algorithm.strip().lower())
    except ValueError as exc:
        raise ExecutionValidationError(
            f"Unsupported hash algorithm {algorithm!r}",
            details={"field": "algorithm", "value": algorithm},
        ) from exc


def _coerce_domain(domain: str | bytes | None) -> bytes:
    """Validate and encode a domain-separation label."""

    if domain is None:
        return b""
    if isinstance(domain, str):
        if "\x00" in domain:
            raise ExecutionValidationError(
                "domain must not contain NUL characters",
                details={"field": "domain"},
            )
        return domain.encode("utf-8")
    if isinstance(domain, bytes):
        if b"\x00" in domain:
            raise ExecutionValidationError(
                "domain must not contain NUL bytes",
                details={"field": "domain"},
            )
        return domain
    raise ExecutionValidationError(
        "domain must be a string or bytes",
        details={"field": "domain", "value_type": type(domain).__name__},
    )


def _coerce_seed(seed: object) -> int:
    """Validate an unsigned 64-bit hash seed."""

    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ExecutionValidationError(
            "seed must be an unsigned 64-bit integer",
            details={"field": "seed", "value_type": type(seed).__name__},
        )
    if seed < 0 or seed > _UINT64_MASK:
        raise ExecutionValidationError(
            "seed must be between 0 and 2**64 - 1",
            details={"field": "seed", "value": seed},
        )
    return seed


def _coerce_key_bytes(
    key: object,
    *,
    field_name: str = "key",
    allow_empty: bool = False,
) -> bytes:
    """Return ``key`` as UTF-8 bytes with strict type validation."""

    if isinstance(key, str):
        if not allow_empty and key == "":
            raise ExecutionValidationError(
                f"{field_name} must be non-empty",
                details={"field": field_name},
            )
        return key.encode("utf-8")
    if isinstance(key, bytes):
        if not allow_empty and not key:
            raise ExecutionValidationError(
                f"{field_name} must be non-empty",
                details={"field": field_name},
            )
        return key
    raise ExecutionValidationError(
        f"{field_name} must be a string or bytes",
        details={"field": field_name, "value_type": type(key).__name__},
    )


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
    """Validate an optional identifier, allowing ``None``."""

    if value is None:
        return None
    return _validate_identifier(value, field_name=field_name)


def _validate_weight(value: object, *, field_name: str) -> float:
    """Validate a finite strictly positive node weight."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExecutionValidationError(
            f"{field_name} must be a finite positive number",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    weight = float(value)
    if not math.isfinite(weight) or weight <= 0.0:
        raise ExecutionValidationError(
            f"{field_name} must be a finite positive number",
            details={"field": field_name, "value": value},
        )
    return weight


def _coerce_node_weights(
    nodes: NodeWeights | None,
    *,
    default_weight: float = 1.0,
    field_name: str = "nodes",
) -> dict[str, float]:
    """Normalize node mappings or iterables into a deterministic weight map."""

    normalized: dict[str, float] = {}
    if nodes is None:
        return normalized
    if isinstance(nodes, (str, bytes)):
        raise ExecutionValidationError(
            f"{field_name} must be a mapping or iterable of node identifiers",
            details={"field": field_name, "value_type": type(nodes).__name__},
        )
    if isinstance(nodes, Mapping):
        entries: Iterable[object] = nodes.items()
    else:
        try:
            entries = iter(nodes)
        except TypeError as exc:
            raise ExecutionValidationError(
                f"{field_name} must be a mapping or iterable",
                details={"field": field_name, "value_type": type(nodes).__name__},
            ) from exc
    for entry in entries:
        if isinstance(entry, str):
            node_id = _validate_identifier(entry, field_name="node_id")
            weight_value: object = default_weight
        else:
            if not isinstance(entry, (tuple, list)) or len(entry) != 2:
                raise ExecutionValidationError(
                    "node entries must be identifiers or (node_id, weight) pairs",
                    details={"field": field_name, "entry": repr(entry)},
                )
            node_id = _validate_identifier(entry[0], field_name="node_id")
            weight_value = entry[1]
        if node_id in normalized:
            raise ExecutionValidationError(
                f"Duplicate node identifier {node_id!r}",
                details={"field": field_name, "node_id": node_id},
            )
        normalized[node_id] = _validate_weight(
            weight_value,
            field_name=f"weight[{node_id!r}]",
        )
    return normalized


def _compose_domain(domain: bytes, component: bytes) -> bytes:
    """Length-prefix two byte strings for collision-free domain composition."""

    return (
        len(domain).to_bytes(4, "big")
        + domain
        + len(component).to_bytes(4, "big")
        + component
    )


def _digest64(
    key_bytes: bytes,
    algorithm: HashAlgorithm,
    domain: bytes,
    seed: int,
) -> int:
    """Compute a stable unsigned 64-bit digest with domain separation."""

    message = (
        len(domain).to_bytes(4, "big")
        + domain
        + seed.to_bytes(8, "big")
        + key_bytes
    )
    if algorithm is HashAlgorithm.SHA256:
        digest = hashlib.sha256(message).digest()
    else:
        digest = hashlib.blake2b(message, digest_size=8).digest()
    return int.from_bytes(digest[:8], "big")


def sha256_hash64(
    key: HashKey,
    *,
    domain: str | bytes | None = None,
    seed: int = 0,
) -> int:
    """Return a deterministic unsigned 64-bit SHA-256 hash of ``key``."""

    key_bytes = _coerce_key_bytes(key)
    domain_bytes = _coerce_domain(domain)
    normalized_seed = _coerce_seed(seed)
    return _digest64(key_bytes, HashAlgorithm.SHA256, domain_bytes, normalized_seed)


def blake2b_hash64(
    key: HashKey,
    *,
    domain: str | bytes | None = None,
    seed: int = 0,
) -> int:
    """Return a deterministic unsigned 64-bit BLAKE2b hash of ``key``."""

    key_bytes = _coerce_key_bytes(key)
    domain_bytes = _coerce_domain(domain)
    normalized_seed = _coerce_seed(seed)
    return _digest64(key_bytes, HashAlgorithm.BLAKE2B, domain_bytes, normalized_seed)


def stable_hash64(
    key: HashKey,
    *,
    algorithm: HashAlgorithm | str = HashAlgorithm.SHA256,
    domain: str | bytes | None = None,
    seed: int = 0,
) -> int:
    """Return a stable 64-bit hash using the selected algorithm."""

    normalized_algorithm = _coerce_algorithm(algorithm)
    if normalized_algorithm is HashAlgorithm.SHA256:
        return sha256_hash64(key, domain=domain, seed=seed)
    return blake2b_hash64(key, domain=domain, seed=seed)


def derive_hash_key(
    tenant_id: str | None,
    workflow_id: str,
    run_id: str | None = None,
    *,
    domain: str = _DEFAULT_KEY_DERIVATION_DOMAIN,
    node_id: str | None = None,
) -> str:
    """Derive a domain-separated routing key from workflow identity fields.

    ``None`` values are preserved distinctly from empty strings, though empty
    identifiers are rejected.  The returned string contains the domain and a
    full SHA-256 digest and can be fed directly into any hash policy.
    """

    normalized_domain = _validate_identifier(domain, field_name="domain")
    normalized_workflow = _validate_identifier(workflow_id, field_name="workflow_id")
    normalized_tenant = _validate_optional_identifier(tenant_id, field_name="tenant_id")
    normalized_run = _validate_optional_identifier(run_id, field_name="run_id")
    normalized_node = _validate_optional_identifier(node_id, field_name="node_id")
    document = json.dumps(
        {
            "domain": normalized_domain,
            "node_id": normalized_node,
            "run_id": normalized_run,
            "tenant_id": normalized_tenant,
            "workflow_id": normalized_workflow,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(document).hexdigest()
    return f"{normalized_domain}:{digest}"


def jump_consistent_hash(
    key: HashKey,
    num_buckets: int,
    *,
    algorithm: HashAlgorithm | str = HashAlgorithm.SHA256,
    domain: str | bytes | None = None,
    seed: int = 0,
) -> int:
    """Map ``key`` to a bucket in ``[0, num_buckets)`` using jump hashing.

    The algorithm is the Google jump consistent hash: increasing the bucket
    count moves only keys assigned to newly added buckets.  A zero bucket
    count returns ``-1``, matching the conventional sentinel.
    """

    key_bytes = _coerce_key_bytes(key)
    if isinstance(num_buckets, bool) or not isinstance(num_buckets, int):
        raise ExecutionValidationError(
            "num_buckets must be a non-negative integer",
            details={"field": "num_buckets", "value_type": type(num_buckets).__name__},
        )
    if num_buckets < 0:
        raise ExecutionValidationError(
            "num_buckets must be a non-negative integer",
            details={"field": "num_buckets", "value": num_buckets},
        )
    normalized_algorithm = _coerce_algorithm(algorithm)
    domain_bytes = _coerce_domain(domain)
    normalized_seed = _coerce_seed(seed)
    if num_buckets == 0:
        return -1
    working_key = _digest64(
        key_bytes,
        normalized_algorithm,
        domain_bytes,
        normalized_seed,
    )
    bucket = -1
    candidate = 0
    while candidate < num_buckets:
        bucket = candidate
        working_key = (
            working_key * _JUMP_MULTIPLIER + 1
        ) & _UINT64_MASK
        candidate = ((bucket + 1) << 31) // ((working_key >> 33) + 1)
    return bucket


def _rendezvous_score_bytes(
    key_bytes: bytes,
    node_id: str,
    weight: float,
    algorithm: HashAlgorithm,
    domain: bytes,
    seed: int,
) -> float:
    """Compute a lower-is-better weighted HRW score for one node."""

    node_bytes = node_id.encode("utf-8")
    node_domain = _compose_domain(domain, node_bytes)
    digest = _digest64(key_bytes, algorithm, node_domain, seed)
    uniform = ((digest >> 11) + 0.5) / _TOP53_DENOMINATOR
    return -math.log(uniform) / weight


def rendezvous_score(
    key: HashKey,
    node_id: str,
    *,
    weight: float = 1.0,
    algorithm: HashAlgorithm | str = HashAlgorithm.SHA256,
    domain: str | bytes | None = None,
    seed: int = 0,
) -> float:
    """Return a weighted rendezvous (HRW) score; lower values are preferred.

    Scores are sampled from an exponential distribution with rate ``weight``.
    The minimum-score node therefore wins with probability proportional to
    its weight.
    """

    key_bytes = _coerce_key_bytes(key)
    normalized_node = _validate_identifier(node_id, field_name="node_id")
    normalized_weight = _validate_weight(weight, field_name="weight")
    normalized_algorithm = _coerce_algorithm(algorithm)
    domain_bytes = _coerce_domain(domain)
    normalized_seed = _coerce_seed(seed)
    return _rendezvous_score_bytes(
        key_bytes,
        normalized_node,
        normalized_weight,
        normalized_algorithm,
        domain_bytes,
        normalized_seed,
    )


def rendezvous_scores(
    key: HashKey,
    nodes: NodeWeights | None,
    *,
    weights: Mapping[str, float] | None = None,
    algorithm: HashAlgorithm | str = HashAlgorithm.SHA256,
    domain: str | bytes | None = None,
    seed: int = 0,
) -> dict[str, float]:
    """Return weighted HRW scores for every node, sorted by node identifier."""

    key_bytes = _coerce_key_bytes(key)
    normalized_weights = _coerce_node_weights(nodes)
    if weights is not None:
        overrides = _coerce_node_weights(weights, field_name="weights")
        unknown = sorted(set(overrides) - set(normalized_weights))
        if unknown:
            raise ExecutionValidationError(
                "weights references unknown nodes",
                details={"field": "weights", "unknown_nodes": unknown},
            )
        if not normalized_weights and overrides:
            normalized_weights = dict(overrides)
        else:
            normalized_weights.update(overrides)
    normalized_algorithm = _coerce_algorithm(algorithm)
    domain_bytes = _coerce_domain(domain)
    normalized_seed = _coerce_seed(seed)
    return {
        node_id: _rendezvous_score_bytes(
            key_bytes,
            node_id,
            normalized_weights[node_id],
            normalized_algorithm,
            domain_bytes,
            normalized_seed,
        )
        for node_id in sorted(normalized_weights)
    }


def rendezvous_nodes(
    key: HashKey,
    nodes: NodeWeights | None,
    count: int | None = None,
    *,
    weights: Mapping[str, float] | None = None,
    algorithm: HashAlgorithm | str = HashAlgorithm.SHA256,
    domain: str | bytes | None = None,
    seed: int = 0,
) -> list[str]:
    """Return weighted rendezvous preferences from best to worst."""

    if count is not None:
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ExecutionValidationError(
                "count must be a positive integer or None",
                details={"field": "count", "value_type": type(count).__name__},
            )
    scores = rendezvous_scores(
        key,
        nodes,
        weights=weights,
        algorithm=algorithm,
        domain=domain,
        seed=seed,
    )
    if not scores:
        raise EmptyRingError("rendezvous_nodes")
    ordered = sorted(scores.items(), key=lambda item: (item[1], item[0]))
    ordered_ids = [node_id for node_id, _ in ordered]
    return ordered_ids if count is None else ordered_ids[:count]


def rendezvous_hash(
    key: HashKey,
    nodes: NodeWeights | None,
    *,
    weights: Mapping[str, float] | None = None,
    algorithm: HashAlgorithm | str = HashAlgorithm.SHA256,
    domain: str | bytes | None = None,
    seed: int = 0,
) -> str:
    """Return the highest-ranked weighted rendezvous node for ``key``."""

    return rendezvous_nodes(
        key,
        nodes,
        1,
        weights=weights,
        algorithm=algorithm,
        domain=domain,
        seed=seed,
    )[0]


@dataclass(frozen=True, slots=True)
class VirtualNode:
    """One deterministic point on a consistent hash ring."""

    position: int
    node_id: str
    replica: int


@dataclass(frozen=True, slots=True)
class RingSnapshot:
    """Immutable point-in-time view of a consistent hash ring."""

    algorithm: HashAlgorithm
    replicas: int
    virtual_nodes: tuple[VirtualNode, ...]
    positions: tuple[int, ...]
    node_weights: Mapping[str, float]
    node_shares: Mapping[str, float]
    seed: int = 0

    @property
    def ring(self) -> tuple[VirtualNode, ...]:
        """Alias for :attr:`virtual_nodes`."""

        return self.virtual_nodes

    @property
    def nodes(self) -> Mapping[str, float]:
        """Alias for :attr:`node_weights`."""

        return self.node_weights

    @property
    def total_virtual_nodes(self) -> int:
        """Return the number of virtual nodes in this snapshot."""

        return len(self.virtual_nodes)

    def node_share(self, node_id: str) -> float:
        """Return the estimated key-space share owned by ``node_id``."""

        return float(self.node_shares.get(node_id, 0.0))

    def get_node(self, key: HashKey) -> str:
        """Return the first node clockwise from ``key`` on this snapshot."""

        key_bytes = _coerce_key_bytes(key)
        if not self.virtual_nodes:
            raise EmptyRingError("get_node")
        key_hash = _digest64(
            key_bytes,
            self.algorithm,
            _RING_LOOKUP_DOMAIN,
            self.seed,
        )
        index = bisect_left(self.positions, key_hash)
        if index == len(self.virtual_nodes):
            index = 0
        return self.virtual_nodes[index].node_id

    def get_nodes(self, key: HashKey, count: int) -> list[str]:
        """Return up to ``count`` distinct nodes clockwise from ``key``."""

        key_bytes = _coerce_key_bytes(key)
        normalized_count = _coerce_positive_count(count)
        if not self.virtual_nodes:
            raise EmptyRingError("get_nodes")
        key_hash = _digest64(
            key_bytes,
            self.algorithm,
            _RING_LOOKUP_DOMAIN,
            self.seed,
        )
        start = bisect_left(self.positions, key_hash)
        if start == len(self.virtual_nodes):
            start = 0
        result: list[str] = []
        seen: set[str] = set()
        total = len(self.virtual_nodes)
        for offset in range(total):
            node_id = self.virtual_nodes[(start + offset) % total].node_id
            if node_id not in seen:
                seen.add(node_id)
                result.append(node_id)
                if len(result) >= normalized_count:
                    break
        return result


@dataclass(frozen=True, slots=True)
class RingStats:
    """Immutable summary statistics for a consistent hash ring."""

    node_count: int
    virtual_node_count: int
    replicas: int
    algorithm: HashAlgorithm
    node_weights: Mapping[str, float]
    node_shares: Mapping[str, float]
    seed: int = 0

    @property
    def total_virtual_nodes(self) -> int:
        """Return the total number of virtual nodes."""

        return self.virtual_node_count

    @property
    def node_share_estimates(self) -> Mapping[str, float]:
        """Return the estimated key-space ownership shares by node."""

        return self.node_shares

    def node_share(self, node_id: str) -> float:
        """Return the estimated key-space share for ``node_id``."""

        return float(self.node_shares.get(node_id, 0.0))


def _coerce_positive_count(count: object) -> int:
    """Validate a positive integer count without accepting booleans."""

    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ExecutionValidationError(
            "count must be a positive integer",
            details={"field": "count", "value_type": type(count).__name__},
        )
    return count


def _coerce_virtual_replicas(value: object, *, field_name: str) -> int:
    """Validate a positive integer virtual-node count."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ExecutionValidationError(
            f"{field_name} must be a positive integer",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _build_ring_state(
    weights: Mapping[str, float],
    virtual_counts: Mapping[str, int],
    *,
    algorithm: HashAlgorithm,
    seed: int,
) -> tuple[tuple[VirtualNode, ...], tuple[int, ...], Mapping[str, float]]:
    """Build sorted virtual-node tuples and arc-based ownership estimates."""

    virtual_nodes: list[VirtualNode] = []
    for node_id in sorted(weights):
        count = virtual_counts[node_id]
        for replica in range(count):
            replica_bytes = replica.to_bytes(8, "big")
            point_key = _compose_domain(node_id.encode("utf-8"), replica_bytes)
            position = _digest64(point_key, algorithm, _RING_VNODE_DOMAIN, seed)
            virtual_nodes.append(VirtualNode(position, node_id, replica))
    virtual_nodes.sort(key=lambda item: (item.position, item.node_id, item.replica))
    positions = tuple(item.position for item in virtual_nodes)
    owned: dict[str, int] = {node_id: 0 for node_id in sorted(weights)}
    if virtual_nodes:
        ring_size = 1 << 64
        for index, virtual_node in enumerate(virtual_nodes):
            previous_position = (
                virtual_nodes[index - 1].position
                if index > 0
                else virtual_nodes[-1].position - ring_size
            )
            owned[virtual_node.node_id] += virtual_node.position - previous_position
    shares = MappingProxyType(
        {
            node_id: owned[node_id] / _TWO_POW_64
            for node_id in sorted(weights)
        }
    )
    return tuple(virtual_nodes), positions, shares


class ConsistentHashRing:
    """Thread-safe consistent hash ring with weighted virtual nodes.

    Each node receives ``max(1, round(replicas * weight))`` virtual nodes by
    default.  An explicit ``replicas`` argument to :meth:`add_node` overrides
    the weight-derived count.  Adding or removing a node changes only the arc
    owned by that node, which bounds remapping to its fraction of the ring.
    """

    def __init__(
        self,
        nodes: NodeWeights | None = None,
        *,
        replicas: int = DEFAULT_RING_REPLICAS,
        algorithm: HashAlgorithm | str = HashAlgorithm.SHA256,
        seed: int = 0,
    ) -> None:
        self._replicas = _coerce_virtual_replicas(replicas, field_name="replicas")
        self._algorithm = _coerce_algorithm(algorithm)
        self._seed = _coerce_seed(seed)
        self._lock = RLock()
        self._weights: dict[str, float] = {}
        self._virtual_counts: dict[str, int] = {}
        self._virtual_nodes: tuple[VirtualNode, ...] = ()
        self._positions: tuple[int, ...] = ()
        self._shares: Mapping[str, float] = MappingProxyType({})
        for node_id, weight in _coerce_node_weights(nodes).items():
            self.add_node(node_id, weight)

    @property
    def replicas(self) -> int:
        """Return the base virtual-node count per unit weight."""

        return self._replicas

    @property
    def algorithm(self) -> HashAlgorithm:
        """Return the hash algorithm used by this ring."""

        return self._algorithm

    @property
    def seed(self) -> int:
        """Return the ring's deterministic hash seed."""

        return self._seed

    @property
    def node_weights(self) -> Mapping[str, float]:
        """Return an immutable snapshot of current node weights."""

        with self._lock:
            return MappingProxyType(dict(self._weights))

    @property
    def node_ids(self) -> tuple[str, ...]:
        """Return registered node identifiers in deterministic order."""

        with self._lock:
            return tuple(sorted(self._weights))

    @property
    def nodes(self) -> Mapping[str, float]:
        """Alias for :attr:`node_weights`."""

        return self.node_weights

    @property
    def virtual_nodes(self) -> tuple[VirtualNode, ...]:
        """Return the immutable virtual-node ring in clockwise order."""

        with self._lock:
            return self._virtual_nodes

    @property
    def positions(self) -> tuple[int, ...]:
        """Return sorted virtual-node positions."""

        with self._lock:
            return self._positions

    @property
    def virtual_node_count(self) -> int:
        """Return the number of virtual nodes on the ring."""

        with self._lock:
            return len(self._virtual_nodes)

    @property
    def node_share_estimates(self) -> Mapping[str, float]:
        """Return estimated key-space shares derived from ring arc lengths."""

        with self._lock:
            return self._shares

    def __len__(self) -> int:
        """Return the number of physical nodes on the ring."""

        with self._lock:
            return len(self._weights)

    def __contains__(self, node_id: object) -> bool:
        """Return whether ``node_id`` is currently registered."""

        with self._lock:
            return node_id in self._weights

    def add_node(
        self,
        node_id: str,
        weight: float = 1.0,
        *,
        replicas: int | None = None,
    ) -> None:
        """Add a node or replace its weight and virtual-node count.

        Re-adding an existing node updates its ownership without duplicating
        ring positions.  When ``replicas`` is omitted, the virtual-node count
        is ``max(1, round(self.replicas * weight))``.
        """

        normalized_id = _validate_identifier(node_id, field_name="node_id")
        normalized_weight = _validate_weight(weight, field_name="weight")
        if replicas is None:
            virtual_count = max(1, round(self._replicas * normalized_weight))
        else:
            virtual_count = _coerce_virtual_replicas(replicas, field_name="replicas")
        with self._lock:
            self._weights[normalized_id] = normalized_weight
            self._virtual_counts[normalized_id] = virtual_count
            self._rebuild_locked()

    def remove_node(self, node_id: str) -> bool:
        """Remove a node and all of its virtual nodes.

        Returns ``True`` when the node existed and ``False`` otherwise.
        """

        normalized_id = _validate_identifier(node_id, field_name="node_id")
        with self._lock:
            if normalized_id not in self._weights:
                return False
            del self._weights[normalized_id]
            del self._virtual_counts[normalized_id]
            self._rebuild_locked()
            return True

    def clear(self) -> None:
        """Remove every node from the ring."""

        with self._lock:
            self._weights.clear()
            self._virtual_counts.clear()
            self._rebuild_locked()

    def _rebuild_locked(self) -> None:
        """Rebuild sorted ring entries and share estimates while holding lock."""

        virtual_nodes, positions, shares = _build_ring_state(
            self._weights,
            self._virtual_counts,
            algorithm=self._algorithm,
            seed=self._seed,
        )
        self._virtual_nodes = virtual_nodes
        self._positions = positions
        self._shares = shares

    def get_node(self, key: HashKey) -> str:
        """Return the node owning ``key`` on the ring."""

        key_bytes = _coerce_key_bytes(key)
        with self._lock:
            if not self._virtual_nodes:
                raise EmptyRingError("get_node")
            key_hash = _digest64(
                key_bytes,
                self._algorithm,
                _RING_LOOKUP_DOMAIN,
                self._seed,
            )
            index = bisect_left(self._positions, key_hash)
            if index == len(self._virtual_nodes):
                index = 0
            return self._virtual_nodes[index].node_id

    def get_nodes(self, key: HashKey, count: int) -> list[str]:
        """Return distinct replicas in clockwise ring order from ``key``.

        If ``count`` exceeds the number of physical nodes, all nodes are
        returned once.  An empty ring raises :class:`EmptyRingError`.
        """

        key_bytes = _coerce_key_bytes(key)
        normalized_count = _coerce_positive_count(count)
        with self._lock:
            if not self._virtual_nodes:
                raise EmptyRingError("get_nodes")
            key_hash = _digest64(
                key_bytes,
                self._algorithm,
                _RING_LOOKUP_DOMAIN,
                self._seed,
            )
            start = bisect_left(self._positions, key_hash)
            if start == len(self._virtual_nodes):
                start = 0
            result: list[str] = []
            seen: set[str] = set()
            total = len(self._virtual_nodes)
            for offset in range(total):
                node_id = self._virtual_nodes[(start + offset) % total].node_id
                if node_id in seen:
                    continue
                seen.add(node_id)
                result.append(node_id)
                if len(result) >= normalized_count:
                    break
            return result

    def node_share(self, node_id: str) -> float:
        """Return the estimated key-space share for ``node_id`` (0 if absent)."""

        with self._lock:
            return float(self._shares.get(node_id, 0.0))

    def snapshot(self) -> RingSnapshot:
        """Return an immutable, lookup-capable snapshot of the ring."""

        with self._lock:
            return RingSnapshot(
                algorithm=self._algorithm,
                replicas=self._replicas,
                virtual_nodes=self._virtual_nodes,
                positions=self._positions,
                node_weights=MappingProxyType(dict(self._weights)),
                node_shares=self._shares,
                seed=self._seed,
            )

    def stats(self) -> RingStats:
        """Return immutable ring size and ownership statistics."""

        with self._lock:
            return RingStats(
                node_count=len(self._weights),
                virtual_node_count=len(self._virtual_nodes),
                replicas=self._replicas,
                algorithm=self._algorithm,
                node_weights=MappingProxyType(dict(self._weights)),
                node_shares=self._shares,
                seed=self._seed,
            )


sha256_64 = sha256_hash64
blake2b_64 = blake2b_hash64
stable_hash = stable_hash64
jump_hash = jump_consistent_hash
weighted_rendezvous_hash = rendezvous_hash
derive_routing_key = derive_hash_key


__all__ = [
    "ConsistentHashRing",
    "DEFAULT_RING_REPLICAS",
    "HashAlgorithm",
    "HashKey",
    "NodeWeights",
    "RingSnapshot",
    "RingStats",
    "VirtualNode",
    "blake2b_64",
    "blake2b_hash64",
    "derive_hash_key",
    "derive_routing_key",
    "jump_consistent_hash",
    "jump_hash",
    "rendezvous_hash",
    "rendezvous_nodes",
    "rendezvous_score",
    "rendezvous_scores",
    "sha256_64",
    "sha256_hash64",
    "stable_hash",
    "stable_hash64",
    "weighted_rendezvous_hash",
]

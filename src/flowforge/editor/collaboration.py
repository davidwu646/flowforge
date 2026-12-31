"""Collaboration primitives: presence, version vectors, and document merging."""

from __future__ import annotations

import copy
import hashlib
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .document import EditorDocument
from .serialization import document_from_dict, document_to_dict

_MISSING = object()
_UNSET = object()


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def color_for_user(user_id: str) -> str:
    """Return a stable, deterministic color for a user id."""

    if not isinstance(user_id, str) or not user_id:
        raise ValueError("user_id must be a non-empty string")
    digest = hashlib.sha256(user_id.encode("utf-8")).hexdigest()
    return f"#{digest[:6]}"


def _normalize_cursor(cursor: Any) -> Any:
    if cursor is None:
        return None
    if isinstance(cursor, Mapping):
        if "x" not in cursor or "y" not in cursor:
            raise ValueError("cursor mapping must contain x and y")
        if not _is_number(cursor["x"]) or not _is_number(cursor["y"]):
            raise ValueError("cursor x and y must be numbers")
        return copy.deepcopy(dict(cursor))
    if isinstance(cursor, (str, bytes, bytearray)) or not isinstance(cursor, Sequence):
        raise ValueError("cursor must be a mapping or a two-number sequence")
    if len(cursor) != 2 or not _is_number(cursor[0]) or not _is_number(cursor[1]):
        raise ValueError("cursor sequence must contain exactly two numbers")
    return (cursor[0], cursor[1])


def _normalize_selection(selection: Any) -> frozenset[str]:
    if selection is None:
        return frozenset()
    if isinstance(selection, str):
        selection = [selection]
    if isinstance(selection, (bytes, bytearray, Mapping)):
        raise ValueError("selection must be an iterable of node ids")
    try:
        items = list(selection)
    except TypeError as exc:
        raise ValueError("selection must be an iterable of node ids") from exc
    normalized: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item:
            raise ValueError("selection entries must be non-empty strings")
        normalized.append(item)
    return frozenset(normalized)


@dataclass(frozen=True, slots=True)
class Presence:
    """Ephemeral collaboration presence for one user."""

    user_id: str
    color: str | None = None
    cursor: Any = None
    selection: frozenset[str] = frozenset()
    last_seen: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.user_id, str) or not self.user_id:
            raise ValueError("user_id must be a non-empty string")
        color = self.color or color_for_user(self.user_id)
        if not isinstance(color, str) or not color:
            raise ValueError("color must be a non-empty string")
        object.__setattr__(self, "color", color)
        object.__setattr__(self, "cursor", _normalize_cursor(self.cursor))
        object.__setattr__(self, "selection", _normalize_selection(self.selection))
        if not _is_number(self.last_seen):
            raise ValueError("last_seen must be a number")
        object.__setattr__(self, "last_seen", float(self.last_seen))

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of this presence."""

        return {
            "user_id": self.user_id,
            "color": self.color,
            "cursor": copy.deepcopy(self.cursor),
            "selection": sorted(self.selection),
            "last_seen": self.last_seen,
        }


class PresenceTracker:
    """In-memory presence registry with injectable time and expiry."""

    def __init__(
        self,
        clock: Callable[[], float] | None = None,
        ttl: float = 30.0,
        *,
        timeout: float | None = None,
    ) -> None:
        if timeout is not None:
            ttl = timeout
        if isinstance(ttl, bool) or not _is_number(ttl) or ttl <= 0:
            raise ValueError("ttl must be a positive number")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        self._clock = clock or time.monotonic
        self._ttl = float(ttl)
        self._presences: dict[str, Presence] = {}

    @property
    def presences(self) -> dict[str, Presence]:
        """Return a shallow copy of currently tracked presences."""

        return dict(self._presences)

    @property
    def ttl(self) -> float:
        return self._ttl

    def _now(self) -> float:
        value = self._clock()
        if not _is_number(value):
            raise TypeError("clock must return a number")
        return float(value)

    def join(
        self,
        user_id: str,
        cursor: Any = None,
        selection: Iterable[str] | str | None = (),
        color: str | None = None,
    ) -> Presence:
        """Add or refresh a user's presence."""

        now = self._now()
        existing = self._presences.get(user_id)
        if color is None and existing is not None:
            color = existing.color
        presence = Presence(
            user_id=user_id,
            color=color,
            cursor=cursor,
            selection=selection or (),
            last_seen=now,
        )
        self._presences[user_id] = presence
        return presence

    def leave(self, user_id: str) -> Presence | None:
        """Remove a user from presence tracking, if present."""

        return self._presences.pop(user_id, None)

    def update(
        self,
        user_id: str,
        cursor: Any = _UNSET,
        selection: Any = _UNSET,
        color: Any = _UNSET,
    ) -> Presence:
        """Update selected presence fields and refresh last_seen."""

        if user_id not in self._presences:
            raise KeyError(user_id)
        existing = self._presences[user_id]
        next_cursor = existing.cursor if cursor is _UNSET else cursor
        next_selection = existing.selection if selection is _UNSET else selection
        next_color = existing.color if color is _UNSET else color
        presence = Presence(
            user_id=user_id,
            color=next_color,
            cursor=next_cursor,
            selection=next_selection,
            last_seen=self._now(),
        )
        self._presences[user_id] = presence
        return presence

    def touch(self, user_id: str) -> Presence:
        """Refresh a user's last_seen timestamp."""

        return self.update(user_id)

    def expire(self, now: float | None = None) -> list[Presence]:
        """Remove and return presences whose age reached the ttl."""

        current = self._now() if now is None else float(now)
        expired = [
            presence
            for presence in self._presences.values()
            if current - presence.last_seen >= self._ttl
        ]
        for presence in expired:
            self._presences.pop(presence.user_id, None)
        return expired

    def active(self, now: float | None = None) -> dict[str, Presence]:
        """Expire stale entries and return a copy of active presences."""

        self.expire(now)
        return self.presences

    def get(self, user_id: str, default: Any = None) -> Presence | Any:
        return self._presences.get(user_id, default)

    def __contains__(self, user_id: object) -> bool:
        return user_id in self._presences

    def __len__(self) -> int:
        return len(self._presences)

    def __iter__(self):
        return iter(self._presences)

    def __getitem__(self, user_id: str) -> Presence:
        return self._presences[user_id]


class VersionVector:
    """Sparse version vector supporting merge and causality comparison."""

    def __init__(
        self,
        entries: Mapping[str, int] | Iterable[tuple[str, int]] | None = None,
        **counts: int,
    ) -> None:
        self._entries: dict[str, int] = {}
        if entries is not None:
            source = entries.items() if isinstance(entries, Mapping) else entries
            for actor, value in source:
                self._set(actor, value)
        for actor, value in counts.items():
            self._set(actor, value)

    def _set(self, actor: str, value: int) -> None:
        if not isinstance(actor, str) or not actor:
            raise ValueError("version vector actor must be a non-empty string")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("version vector values must be non-negative integers")
        if value == 0:
            self._entries.pop(actor, None)
        else:
            self._entries[actor] = value

    @classmethod
    def from_dict(cls, data: Mapping[str, int]) -> VersionVector:
        return cls(data)

    def to_dict(self) -> dict[str, int]:
        return dict(self._entries)

    def increment(self, actor: str, amount: int = 1) -> VersionVector:
        """Increment an actor's counter in place and return this vector."""

        if not isinstance(actor, str) or not actor:
            raise ValueError("actor must be a non-empty string")
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise ValueError("amount must be a positive integer")
        self._entries[actor] = self._entries.get(actor, 0) + amount
        return self

    def merge(self, other: VersionVector | Mapping[str, int]) -> VersionVector:
        """Return a new vector containing the component-wise maximum."""

        other_vector = other if isinstance(other, VersionVector) else VersionVector(other)
        merged: dict[str, int] = dict(self._entries)
        for actor, value in other_vector._entries.items():
            merged[actor] = max(merged.get(actor, 0), value)
        return VersionVector(merged)

    def merge_inplace(self, other: VersionVector | Mapping[str, int]) -> VersionVector:
        """Merge another vector into this vector in place and return self."""

        other_vector = other if isinstance(other, VersionVector) else VersionVector(other)
        for actor, value in other_vector._entries.items():
            if value > self._entries.get(actor, 0):
                self._entries[actor] = value
        return self

    def _compare_counts(self, other: VersionVector | Mapping[str, int]) -> tuple[bool, bool]:
        other_vector = other if isinstance(other, VersionVector) else VersionVector(other)
        actors = set(self._entries) | set(other_vector._entries)
        self_greater = any(
            self._entries.get(actor, 0) > other_vector._entries.get(actor, 0)
            for actor in actors
        )
        other_greater = any(
            other_vector._entries.get(actor, 0) > self._entries.get(actor, 0)
            for actor in actors
        )
        return self_greater, other_greater

    def compare(self, other: VersionVector | Mapping[str, int]) -> str:
        """Return equal, before, after, or concurrent."""

        self_greater, other_greater = self._compare_counts(other)
        if not self_greater and not other_greater:
            return "equal"
        if self_greater and not other_greater:
            return "after"
        if other_greater and not self_greater:
            return "before"
        return "concurrent"

    def dominates(self, other: VersionVector | Mapping[str, int]) -> bool:
        """Return True when every component is greater than or equal to other."""

        _, other_greater = self._compare_counts(other)
        return not other_greater

    def concurrent(self, other: VersionVector | Mapping[str, int]) -> bool:
        return self.compare(other) == "concurrent"

    def copy(self) -> VersionVector:
        return VersionVector(self._entries)

    def get(self, actor: str, default: int = 0) -> int:
        return self._entries.get(actor, default)

    def keys(self):
        return self._entries.keys()

    def values(self):
        return self._entries.values()

    def items(self):
        return self._entries.items()

    def __getitem__(self, actor: str) -> int:
        return self._entries.get(actor, 0)

    def __contains__(self, actor: object) -> bool:
        return actor in self._entries

    def __iter__(self):
        return iter(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, VersionVector):
            return self._entries == other._entries
        if isinstance(other, Mapping):
            try:
                return self._entries == VersionVector(other)._entries
            except (TypeError, ValueError):
                return False
        return NotImplemented

    def __repr__(self) -> str:
        return f"VersionVector({self._entries!r})"


@dataclass(frozen=True, slots=True)
class Conflict:
    """Description of a conflict resolved while merging documents."""

    kind: str
    entity_type: str
    entity_id: str
    field: str | None = None
    base: Any = None
    ours: Any = None
    theirs: Any = None
    resolution: str = "ours"
    resolved_value: Any = None

    @property
    def path(self) -> str:
        path = f"{self.entity_type}:{self.entity_id}"
        return f"{path}.{self.field}" if self.field else path

    @property
    def node_id(self) -> str | None:
        return self.entity_id if self.entity_type == "node" else None

    @property
    def edge_id(self) -> str | None:
        return self.entity_id if self.entity_type == "edge" else None

    @property
    def group_id(self) -> str | None:
        return self.entity_id if self.entity_type == "group" else None


@dataclass(frozen=True, slots=True)
class MergeResult:
    """Merged document together with conflict and auto-merge details."""

    document: EditorDocument
    conflicts: tuple[Conflict, ...] = ()
    auto_merged: tuple[str, ...] = ()

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicts)


def _clone(value: Any) -> Any:
    if value is _MISSING:
        return _MISSING
    return copy.deepcopy(value)


def _visible(value: Any) -> Any:
    return None if value is _MISSING else _clone(value)


def _ordered_keys(*mappings: Mapping[str, Any]) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()
    for mapping in mappings:
        for key in mapping:
            if key not in seen:
                seen.add(key)
                keys.append(key)
    return keys


def _record_auto(auto_merged: list[str], seen: set[str], path: str) -> None:
    if path not in seen:
        auto_merged.append(path)
        seen.add(path)


def _ensure_node_port(node: dict[str, Any], field: str, port_id: str) -> None:
    ports = node.get(field)
    if ports is None:
        ports = []
        node[field] = ports
    elif not isinstance(ports, list):
        if isinstance(ports, tuple):
            ports = list(ports)
            node[field] = ports
        else:
            return
    for port in ports:
        if isinstance(port, Mapping) and port.get("id") == port_id:
            return
    ports.append({"id": port_id})


def _field_auto_path(entity_type: str, entity_id: str, field_path: str) -> str:
    return f"{entity_type}:{entity_id}.{field_path}"


def _merge_value(
    base_value: Any,
    ours_value: Any,
    theirs_value: Any,
    *,
    entity_type: str,
    entity_id: str,
    field_path: str,
    strategy: str,
    conflicts: list[Conflict],
    auto_merged: list[str],
    auto_seen: set[str],
) -> Any:
    if ours_value == theirs_value:
        if ours_value != base_value:
            _record_auto(
                auto_merged,
                auto_seen,
                _field_auto_path(entity_type, entity_id, field_path),
            )
        return _clone(ours_value)
    if ours_value == base_value:
        _record_auto(
            auto_merged,
            auto_seen,
            _field_auto_path(entity_type, entity_id, field_path),
        )
        return _clone(theirs_value)
    if theirs_value == base_value:
        _record_auto(
            auto_merged,
            auto_seen,
            _field_auto_path(entity_type, entity_id, field_path),
        )
        return _clone(ours_value)
    if (
        isinstance(ours_value, Mapping)
        and isinstance(theirs_value, Mapping)
        and (base_value is _MISSING or isinstance(base_value, Mapping))
    ):
        base_mapping = base_value if isinstance(base_value, Mapping) else {}
        merged: dict[str, Any] = {}
        for key in _ordered_keys(base_mapping, ours_value, theirs_value):
            merged_value = _merge_value(
                base_mapping.get(key, _MISSING),
                ours_value.get(key, _MISSING),
                theirs_value.get(key, _MISSING),
                entity_type=entity_type,
                entity_id=entity_id,
                field_path=f"{field_path}.{key}" if field_path else str(key),
                strategy=strategy,
                conflicts=conflicts,
                auto_merged=auto_merged,
                auto_seen=auto_seen,
            )
            if merged_value is not _MISSING:
                merged[key] = merged_value
        return merged

    kind = (
        "delete_modify"
        if ours_value is _MISSING or theirs_value is _MISSING
        else "field"
    )
    resolved = ours_value if strategy == "ours" else theirs_value
    conflicts.append(
        Conflict(
            kind=kind,
            entity_type=entity_type,
            entity_id=entity_id,
            field=field_path,
            base=_visible(base_value),
            ours=_visible(ours_value),
            theirs=_visible(theirs_value),
            resolution=strategy,
            resolved_value=_visible(resolved),
        )
    )
    return _clone(resolved)


def _merge_entity(
    entity_type: str,
    entity_id: str,
    base_entity: Mapping[str, Any] | None,
    ours_entity: Mapping[str, Any] | None,
    theirs_entity: Mapping[str, Any] | None,
    *,
    strategy: str,
    conflicts: list[Conflict],
    auto_merged: list[str],
    auto_seen: set[str],
) -> dict[str, Any] | None:
    entity_path = f"{entity_type}:{entity_id}"

    if base_entity is None:
        if ours_entity is None and theirs_entity is None:
            return None
        if ours_entity is None:
            _record_auto(auto_merged, auto_seen, entity_path)
            return _clone(dict(theirs_entity))
        if theirs_entity is None:
            _record_auto(auto_merged, auto_seen, entity_path)
            return _clone(dict(ours_entity))
        if ours_entity == theirs_entity:
            _record_auto(auto_merged, auto_seen, entity_path)
            return _clone(dict(ours_entity))
        base_entity = {
            key: ours_entity[key]
            for key in ours_entity
            if key in theirs_entity and ours_entity[key] == theirs_entity[key]
        }

    if ours_entity is None and theirs_entity is None:
        _record_auto(auto_merged, auto_seen, entity_path)
        return None

    if ours_entity is None or theirs_entity is None:
        deleted_by_ours = ours_entity is None
        kept = theirs_entity if deleted_by_ours else ours_entity
        if kept == base_entity:
            _record_auto(auto_merged, auto_seen, entity_path)
            return None
        keep = (strategy == "theirs") if deleted_by_ours else (strategy == "ours")
        resolved = dict(kept) if keep else None
        conflicts.append(
            Conflict(
                kind="delete_modify",
                entity_type=entity_type,
                entity_id=entity_id,
                field=None,
                base=_visible(dict(base_entity)),
                ours=_visible(dict(ours_entity)) if ours_entity is not None else None,
                theirs=_visible(dict(theirs_entity)) if theirs_entity is not None else None,
                resolution=strategy,
                resolved_value=_visible(resolved),
            )
        )
        return _clone(resolved)

    merged_entity: dict[str, Any] = {}
    for key in _ordered_keys(base_entity, ours_entity, theirs_entity):
        merged_value = _merge_value(
            base_entity.get(key, _MISSING),
            ours_entity.get(key, _MISSING),
            theirs_entity.get(key, _MISSING),
            entity_type=entity_type,
            entity_id=entity_id,
            field_path=str(key),
            strategy=strategy,
            conflicts=conflicts,
            auto_merged=auto_merged,
            auto_seen=auto_seen,
        )
        if merged_value is not _MISSING:
            merged_entity[key] = merged_value
    return merged_entity


def _merge_section(
    section: str,
    entity_type: str,
    base_items: Sequence[Mapping[str, Any]],
    ours_items: Sequence[Mapping[str, Any]],
    theirs_items: Sequence[Mapping[str, Any]],
    *,
    strategy: str,
    conflicts: list[Conflict],
    auto_merged: list[str],
    auto_seen: set[str],
) -> list[dict[str, Any]]:
    base_map = {str(item["id"]): item for item in base_items}
    ours_map = {str(item["id"]): item for item in ours_items}
    theirs_map = {str(item["id"]): item for item in theirs_items}
    primary, secondary = (
        (ours_map, theirs_map) if strategy == "ours" else (theirs_map, ours_map)
    )
    ordered_ids: list[str] = []
    seen: set[str] = set()
    for mapping in (primary, secondary, base_map):
        for entity_id in mapping:
            if entity_id not in seen:
                seen.add(entity_id)
                ordered_ids.append(entity_id)

    merged_items: list[dict[str, Any]] = []
    for entity_id in ordered_ids:
        merged = _merge_entity(
            entity_type,
            entity_id,
            base_map.get(entity_id),
            ours_map.get(entity_id),
            theirs_map.get(entity_id),
            strategy=strategy,
            conflicts=conflicts,
            auto_merged=auto_merged,
            auto_seen=auto_seen,
        )
        if merged is not None:
            merged_items.append(merged)
    return merged_items


def merge_documents(
    base: EditorDocument,
    ours: EditorDocument,
    theirs: EditorDocument,
    strategy: str = "ours",
) -> MergeResult:
    """Three-way merge nodes, edges, and groups from two document versions."""

    if not all(isinstance(document, EditorDocument) for document in (base, ours, theirs)):
        raise TypeError("merge_documents expects EditorDocument instances")
    if not isinstance(strategy, str) or strategy.lower() not in {"ours", "theirs"}:
        raise ValueError("strategy must be 'ours' or 'theirs'")
    strategy = strategy.lower()

    base_dict = document_to_dict(base)
    ours_dict = document_to_dict(ours)
    theirs_dict = document_to_dict(theirs)
    conflicts: list[Conflict] = []
    auto_merged: list[str] = []
    auto_seen: set[str] = set()

    merged_nodes = _merge_section(
        "nodes",
        "node",
        base_dict.get("nodes", []),
        ours_dict.get("nodes", []),
        theirs_dict.get("nodes", []),
        strategy=strategy,
        conflicts=conflicts,
        auto_merged=auto_merged,
        auto_seen=auto_seen,
    )
    merged_edges = _merge_section(
        "edges",
        "edge",
        base_dict.get("edges", []),
        ours_dict.get("edges", []),
        theirs_dict.get("edges", []),
        strategy=strategy,
        conflicts=conflicts,
        auto_merged=auto_merged,
        auto_seen=auto_seen,
    )
    merged_groups = _merge_section(
        "groups",
        "group",
        base_dict.get("groups", []),
        ours_dict.get("groups", []),
        theirs_dict.get("groups", []),
        strategy=strategy,
        conflicts=conflicts,
        auto_merged=auto_merged,
        auto_seen=auto_seen,
    )

    existing_nodes = {str(node["id"]): node for node in merged_nodes}
    valid_edges: list[dict[str, Any]] = []
    for edge in merged_edges:
        source_node = existing_nodes.get(str(edge.get("source")))
        target_node = existing_nodes.get(str(edge.get("target")))
        if source_node is None or target_node is None:
            _record_auto(auto_merged, auto_seen, f"edge:{edge.get('id')}")
            continue
        _ensure_node_port(source_node, "outputs", str(edge.get("source_port")))
        _ensure_node_port(target_node, "inputs", str(edge.get("target_port")))
        valid_edges.append(edge)
    merged_edges = valid_edges

    valid_groups: list[dict[str, Any]] = []
    for group in merged_groups:
        group_node_ids = [
            node_id
            for node_id in group.get("node_ids", [])
            if str(node_id) in existing_nodes
        ]
        if group_node_ids != list(group.get("node_ids", [])):
            group["node_ids"] = group_node_ids
            _record_auto(auto_merged, auto_seen, f"group:{group.get('id')}.node_ids")
        valid_groups.append(group)
    merged_groups = valid_groups

    shell = ours_dict if strategy == "ours" else theirs_dict
    result_dict = copy.deepcopy(dict(shell))
    result_dict["nodes"] = merged_nodes
    result_dict["edges"] = merged_edges
    result_dict["groups"] = merged_groups
    result_dict["version"] = max(base.version, ours.version, theirs.version) + 1
    merged_document = document_from_dict(result_dict)
    return MergeResult(
        document=merged_document,
        conflicts=tuple(conflicts),
        auto_merged=tuple(auto_merged),
    )


__all__ = [
    "Conflict",
    "MergeResult",
    "Presence",
    "PresenceTracker",
    "VersionVector",
    "color_for_user",
    "merge_documents",
]

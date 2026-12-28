"""Structured, secret-aware diffs for immutable workflow definitions."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from .domain.errors import FlowForgeError
from .domain.models import EdgeDefinition, NodeDefinition, WorkflowDefinition

REDACTED_VALUE = "***"
ChangeType = Literal["added", "removed", "changed"]

_SENSITIVE_FRAGMENTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "credential",
    "authorization",
)
_SENSITIVE_TOKENS = frozenset({"pwd", "passcode", "apikey", "auth", "cookie", "sessionid"})
_SENSITIVE_PREFIXES = frozenset(
    {"api", "access", "private", "secret", "signing", "encryption", "master", "auth"}
)
_SIMPLE_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_METADATA_FIELDS = ("id", "name", "version", "description")


class WorkflowDiffError(FlowForgeError):
    """Base exception for workflow diff failures."""

    code = "WORKFLOW_DIFF_ERROR"


@dataclass(frozen=True, slots=True)
class FieldChange:
    """One metadata, node-field, or nested configuration change."""

    path: str
    change_type: ChangeType
    before: Any = None
    after: Any = None

    @property
    def field(self) -> str:
        return self.path

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "change_type": self.change_type,
            "before": _convert(self.before, redact=False),
            "after": _convert(self.after, redact=False),
        }


@dataclass(frozen=True, slots=True)
class NodeChange:
    """Field and configuration changes for an existing node."""

    node_id: str
    changes: tuple[FieldChange, ...]

    @property
    def changed_fields(self) -> tuple[FieldChange, ...]:
        return self.changes

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "changes": [change.to_dict() for change in self.changes],
        }


NodeDiff = NodeChange


@dataclass(frozen=True, slots=True)
class WorkflowDiff:
    """The complete structural diff between two workflow definitions."""

    before_id: str
    after_id: str
    before_version: str
    after_version: str
    metadata_changes: tuple[FieldChange, ...] = ()
    added_nodes: tuple[NodeDefinition, ...] = ()
    removed_nodes: tuple[NodeDefinition, ...] = ()
    changed_nodes: tuple[NodeChange, ...] = ()
    added_edges: tuple[EdgeDefinition, ...] = ()
    removed_edges: tuple[EdgeDefinition, ...] = ()

    @property
    def workflow_id(self) -> str:
        if self.before_id == self.after_id:
            return self.before_id
        return f"{self.before_id}->{self.after_id}"

    @property
    def has_changes(self) -> bool:
        return bool(
            self.metadata_changes
            or self.added_nodes
            or self.removed_nodes
            or self.changed_nodes
            or self.added_edges
            or self.removed_edges
        )

    @property
    def is_empty(self) -> bool:
        return not self.has_changes

    @property
    def metadata(self) -> tuple[FieldChange, ...]:
        return self.metadata_changes

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "before_id": self.before_id,
            "after_id": self.after_id,
            "before_version": self.before_version,
            "after_version": self.after_version,
            "has_changes": self.has_changes,
            "metadata_changes": [change.to_dict() for change in self.metadata_changes],
            "added_nodes": [node.to_dict() for node in self.added_nodes],
            "removed_nodes": [node.to_dict() for node in self.removed_nodes],
            "changed_nodes": [change.to_dict() for change in self.changed_nodes],
            "added_edges": [edge.to_dict() for edge in self.added_edges],
            "removed_edges": [edge.to_dict() for edge in self.removed_edges],
        }

    def to_text(self) -> str:
        return format_workflow_diff(self)

    def render_text(self) -> str:
        return self.to_text()

    def __str__(self) -> str:
        return self.to_text()


def _key_tokens(key: str) -> tuple[str, ...]:
    expanded = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", key)
    expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", expanded)
    return tuple(part.lower() for part in re.split(r"[^A-Za-z0-9]+", expanded) if part)


def is_sensitive_key(key: str) -> bool:
    """Return whether a configuration key commonly carries secret material."""

    if not isinstance(key, str) or not key:
        return False
    tokens = _key_tokens(key)
    compact = "".join(tokens)
    if any(fragment in compact for fragment in _SENSITIVE_FRAGMENTS):
        return True
    if any(token in _SENSITIVE_TOKENS for token in tokens):
        return True
    if tokens == ("key",):
        return True
    return "key" in tokens and any(token in _SENSITIVE_PREFIXES for token in tokens)


def _convert(value: Any, *, redact: bool) -> Any:
    if isinstance(value, Mapping):
        converted: dict[str, Any] = {}
        for key, nested in value.items():
            key_text = str(key)
            if redact and is_sensitive_key(key_text):
                converted[key_text] = REDACTED_VALUE
            else:
                converted[key_text] = _convert(nested, redact=redact)
        return converted
    if isinstance(value, (list, tuple)):
        return [_convert(item, redact=redact) for item in value]
    return value


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return set(left) == set(right) and all(
            _json_equal(left[key], right[key]) for key in left
        )
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return type(left) is type(right) and left == right


def _join_path(parent: str, key: str) -> str:
    if not parent:
        return key
    if _SIMPLE_KEY.match(key):
        return f"{parent}.{key}"
    return f"{parent}[{json.dumps(key, ensure_ascii=False)}]"


def _emit_value(
    value: Any,
    path: str,
    change_type: ChangeType,
    changes: list[FieldChange],
    *,
    redact: bool,
    sensitive: bool = False,
) -> None:
    if sensitive and redact:
        if change_type == "added":
            changes.append(FieldChange(path, "added", None, REDACTED_VALUE))
        else:
            changes.append(FieldChange(path, "removed", REDACTED_VALUE, None))
        return
    if isinstance(value, Mapping) and value:
        for key in sorted(value, key=str):
            _emit_value(
                value[key],
                _join_path(path, str(key)),
                change_type,
                changes,
                redact=redact,
                sensitive=is_sensitive_key(str(key)),
            )
        return
    if isinstance(value, (list, tuple)) and value:
        for index, item in enumerate(value):
            _emit_value(item, f"{path}[{index}]", change_type, changes, redact=redact)
        return
    snapshot = _convert(value, redact=False)
    if change_type == "added":
        changes.append(FieldChange(path, "added", None, snapshot))
    else:
        changes.append(FieldChange(path, "removed", snapshot, None))


def _diff_value(
    before: Any,
    after: Any,
    path: str,
    changes: list[FieldChange],
    *,
    redact: bool,
    sensitive: bool = False,
) -> None:
    if sensitive:
        if _json_equal(before, after):
            return
        if redact:
            before_value: Any = REDACTED_VALUE
            after_value: Any = REDACTED_VALUE
        else:
            before_value = _convert(before, redact=False)
            after_value = _convert(after, redact=False)
        changes.append(FieldChange(path, "changed", before_value, after_value))
        return
    if isinstance(before, Mapping) and isinstance(after, Mapping):
        for key in sorted(set(before) | set(after), key=str):
            child_path = _join_path(path, str(key))
            child_sensitive = is_sensitive_key(str(key))
            if key not in before:
                _emit_value(
                    after[key], child_path, "added", changes,
                    redact=redact, sensitive=child_sensitive,
                )
            elif key not in after:
                _emit_value(
                    before[key], child_path, "removed", changes,
                    redact=redact, sensitive=child_sensitive,
                )
            else:
                _diff_value(
                    before[key], after[key], child_path, changes,
                    redact=redact, sensitive=child_sensitive,
                )
        return
    if isinstance(before, (list, tuple)) and isinstance(after, (list, tuple)):
        common = min(len(before), len(after))
        for index in range(common):
            _diff_value(
                before[index], after[index], f"{path}[{index}]", changes, redact=redact
            )
        for index in range(common, len(after)):
            _emit_value(after[index], f"{path}[{index}]", "added", changes, redact=redact)
        for index in range(common, len(before)):
            _emit_value(before[index], f"{path}[{index}]", "removed", changes, redact=redact)
        return
    if not _json_equal(before, after):
        changes.append(
            FieldChange(
                path,
                "changed",
                _convert(before, redact=redact),
                _convert(after, redact=redact),
            )
        )


def _sanitized_node(node: NodeDefinition, *, redact: bool) -> NodeDefinition:
    if not redact:
        return node
    return NodeDefinition(id=node.id, type=node.type, name=node.name, config=_convert(node.config, redact=True))


def _diff_nodes(
    before: NodeDefinition,
    after: NodeDefinition,
    *,
    redact: bool,
) -> tuple[FieldChange, ...]:
    changes: list[FieldChange] = []
    before_type, after_type = before.type.value, after.type.value
    if before_type != after_type:
        changes.append(FieldChange("type", "changed", before_type, after_type))
    if before.name != after.name:
        changes.append(FieldChange("name", "changed", before.name, after.name))
    _diff_value(before.config, after.config, "config", changes, redact=redact)
    return tuple(changes)


def diff_workflows(
    before: WorkflowDefinition,
    after: WorkflowDefinition,
    *,
    redact_sensitive: bool = True,
) -> WorkflowDiff:
    """Compute a deterministic structural diff between two workflows."""

    if not isinstance(before, WorkflowDefinition) or not isinstance(after, WorkflowDefinition):
        raise WorkflowDiffError(
            "diff_workflows expects two WorkflowDefinition instances",
            details={"before_type": type(before).__name__, "after_type": type(after).__name__},
        )

    metadata_changes = [
        FieldChange(field_name, "changed", getattr(before, field_name), getattr(after, field_name))
        for field_name in _METADATA_FIELDS
        if getattr(before, field_name) != getattr(after, field_name)
    ]
    before_nodes = {node.id: node for node in before.nodes}
    after_nodes = {node.id: node for node in after.nodes}
    added_nodes = tuple(
        _sanitized_node(after_nodes[node_id], redact=redact_sensitive)
        for node_id in sorted(after_nodes.keys() - before_nodes.keys())
    )
    removed_nodes = tuple(
        _sanitized_node(before_nodes[node_id], redact=redact_sensitive)
        for node_id in sorted(before_nodes.keys() - after_nodes.keys())
    )
    changed_nodes = []
    for node_id in sorted(before_nodes.keys() & after_nodes.keys()):
        node_changes = _diff_nodes(
            before_nodes[node_id], after_nodes[node_id], redact=redact_sensitive
        )
        if node_changes:
            changed_nodes.append(NodeChange(node_id=node_id, changes=node_changes))
    before_edges = {(edge.source, edge.target): edge for edge in before.edges}
    after_edges = {(edge.source, edge.target): edge for edge in after.edges}
    return WorkflowDiff(
        before_id=before.id,
        after_id=after.id,
        before_version=before.version,
        after_version=after.version,
        metadata_changes=tuple(metadata_changes),
        added_nodes=added_nodes,
        removed_nodes=removed_nodes,
        changed_nodes=tuple(changed_nodes),
        added_edges=tuple(
            after_edges[key] for key in sorted(after_edges.keys() - before_edges.keys())
        ),
        removed_edges=tuple(
            before_edges[key] for key in sorted(before_edges.keys() - after_edges.keys())
        ),
    )


def _format_value(value: Any) -> str:
    return json.dumps(_convert(value, redact=False), ensure_ascii=False, sort_keys=True, default=str)


def _format_change(change: FieldChange) -> str:
    if change.change_type == "added":
        return f"+ {change.path}: {_format_value(change.after)}"
    if change.change_type == "removed":
        return f"- {change.path}: {_format_value(change.before)}"
    return f"~ {change.path}: {_format_value(change.before)} -> {_format_value(change.after)}"


def format_workflow_diff(diff: WorkflowDiff) -> str:
    """Render a :class:`WorkflowDiff` as a human-readable text report."""

    if not isinstance(diff, WorkflowDiff):
        raise WorkflowDiffError(
            "format_workflow_diff expects a WorkflowDiff instance",
            details={"value_type": type(diff).__name__},
        )
    lines = [
        f"Workflow diff: {diff.before_id}@{diff.before_version} -> "
        f"{diff.after_id}@{diff.after_version}"
    ]
    if not diff.has_changes:
        lines.append("No changes.")
        return "\n".join(lines)
    if diff.metadata_changes:
        lines.append("Metadata:")
        lines.extend(f"  {_format_change(change)}" for change in diff.metadata_changes)
    if diff.added_nodes or diff.removed_nodes or diff.changed_nodes:
        lines.append("Nodes:")
        for marker, nodes in (("+", diff.added_nodes), ("-", diff.removed_nodes)):
            for node in nodes:
                config = node.to_dict()["config"]
                suffix = f" {_format_value(config)}" if config else ""
                lines.append(f"  {marker} {node.id} ({node.type.value}){suffix}")
        for node_change in diff.changed_nodes:
            lines.append(f"  ~ {node_change.node_id}:")
            lines.extend(f"      {_format_change(c)}" for c in node_change.changes)
    if diff.added_edges or diff.removed_edges:
        lines.append("Edges:")
        for marker, edges in (("+", diff.added_edges), ("-", diff.removed_edges)):
            lines.extend(f"  {marker} {edge.source} -> {edge.target}" for edge in edges)
    return "\n".join(lines)


diff_workflow = diff_workflows

__all__ = [
    "REDACTED_VALUE",
    "WorkflowDiffError",
    "FieldChange",
    "NodeChange",
    "NodeDiff",
    "WorkflowDiff",
    "diff_workflow",
    "diff_workflows",
    "format_workflow_diff",
    "is_sensitive_key",
]

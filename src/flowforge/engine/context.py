"""Execution context with safe variable and template resolution."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from ..domain.errors import ValidationError
from ..domain.models import NodeDefinition, WorkflowDefinition
from .errors import TemplateResolutionError
from .models import _thaw_json

_TOKEN_PATTERN = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_REFERENCE_PATTERN = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*$"
)


def _empty_mapping() -> Mapping[str, Any]:
    return MappingProxyType({})


def _freeze_mapping(value: Mapping[str, Any], *, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValidationError(
            f"ExecutionContext.{field_name} must be a mapping",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    for key in value:
        if not isinstance(key, str):
            raise ValidationError(
                f"ExecutionContext.{field_name} keys must be strings",
                details={"field": field_name, "key_type": type(key).__name__},
            )
    return MappingProxyType(dict(value))


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    return json.dumps(
        _thaw_json(value),
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Immutable, per-node view of a workflow run.

    ``inputs`` contains workflow run inputs, ``node_inputs`` contains outputs of
    direct successful upstream nodes keyed by source node ID, and
    ``node_outputs`` contains outputs of all previously succeeded nodes.
    """

    run_id: str
    workflow: WorkflowDefinition
    inputs: Mapping[str, Any] = field(default_factory=_empty_mapping)
    node: NodeDefinition | None = None
    node_inputs: Mapping[str, Any] = field(default_factory=_empty_mapping)
    node_outputs: Mapping[str, Any] = field(default_factory=_empty_mapping)
    idempotency_key: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.run_id, str) or not self.run_id:
            raise ValidationError(
                "ExecutionContext.run_id must be a non-empty string",
                details={
                    "field": "run_id",
                    "value_type": type(self.run_id).__name__,
                },
            )
        if not isinstance(self.workflow, WorkflowDefinition):
            raise ValidationError(
                "ExecutionContext.workflow must be a WorkflowDefinition",
                details={
                    "field": "workflow",
                    "value_type": type(self.workflow).__name__,
                },
            )
        if self.node is not None and not isinstance(self.node, NodeDefinition):
            raise ValidationError(
                "ExecutionContext.node must be a NodeDefinition or None",
                details={"field": "node", "value_type": type(self.node).__name__},
            )
        if not isinstance(self.idempotency_key, str):
            raise ValidationError(
                "ExecutionContext.idempotency_key must be a string",
                details={
                    "field": "idempotency_key",
                    "value_type": type(self.idempotency_key).__name__,
                },
            )
        object.__setattr__(
            self,
            "inputs",
            _freeze_mapping(self.inputs, field_name="inputs"),
        )
        object.__setattr__(
            self,
            "node_inputs",
            _freeze_mapping(self.node_inputs, field_name="node_inputs"),
        )
        object.__setattr__(
            self,
            "node_outputs",
            _freeze_mapping(self.node_outputs, field_name="node_outputs"),
        )

    @property
    def config(self) -> Mapping[str, Any]:
        """Return the current node's config with templates recursively resolved."""

        if self.node is None:
            return _empty_mapping()
        resolved = self.resolve(self.node.config)
        if not isinstance(resolved, Mapping):
            return _empty_mapping()
        return MappingProxyType(dict(resolved))

    def resolve(self, value: Any) -> Any:
        """Recursively resolve template strings in mappings and sequences."""

        if isinstance(value, str):
            return self.resolve_template(value)
        if isinstance(value, Mapping):
            return {key: self.resolve(nested) for key, nested in value.items()}
        if isinstance(value, list):
            return [self.resolve(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.resolve(item) for item in value)
        return value

    def resolve_template(self, template: str) -> Any:
        """Resolve one template string without using eval.

        An exact template such as ``{{nodes.fetch.output.count}}`` returns the
        referenced value with its original type preserved. Templates embedded
        inside surrounding text are converted to strings.
        """

        if not isinstance(template, str):
            raise ValidationError(
                "resolve_template expects a string",
                details={"field": "template", "value_type": type(template).__name__},
            )
        matches = list(_TOKEN_PATTERN.finditer(template))
        if not matches:
            if "{{" in template or "}}" in template:
                raise TemplateResolutionError(template, reason="malformed_template")
            return template
        if len(matches) == 1 and matches[0].span() == (0, len(template)):
            return self.resolve_reference(matches[0].group(1).strip())

        chunks: list[str] = []
        cursor = 0
        for match in matches:
            literal = template[cursor : match.start()]
            if "{{" in literal or "}}" in literal:
                raise TemplateResolutionError(template, reason="malformed_template")
            chunks.append(literal)
            resolved = self.resolve_reference(match.group(1).strip())
            chunks.append(_stringify(resolved))
            cursor = match.end()
        tail = template[cursor:]
        if "{{" in tail or "}}" in tail:
            raise TemplateResolutionError(template, reason="malformed_template")
        chunks.append(tail)
        return "".join(chunks)

    def resolve_reference(self, reference: str) -> Any:
        """Resolve a dotted reference such as ``nodes.step.output.field``."""

        if not isinstance(reference, str):
            raise TemplateResolutionError(
                repr(reference),
                reason="malformed_reference",
            )
        normalized = reference.strip()
        if _REFERENCE_PATTERN.fullmatch(normalized) is None:
            raise TemplateResolutionError(
                normalized,
                reason="malformed_reference",
            )
        parts = normalized.split(".")
        root = parts[0]
        segments = parts[1:]

        if root == "nodes":
            if len(parts) < 3 or parts[2] != "output":
                raise TemplateResolutionError(
                    normalized,
                    reason="invalid_node_reference",
                )
            node_id = parts[1]
            if not any(node.id == node_id for node in self.workflow.nodes):
                raise TemplateResolutionError(
                    normalized,
                    reason="node_not_found",
                    details={"node_id": node_id},
                )
            if node_id not in self.node_outputs:
                raise TemplateResolutionError(
                    normalized,
                    reason="node_output_unavailable",
                    details={"node_id": node_id},
                )
            return self._walk(
                self.node_outputs[node_id],
                parts[3:],
                reference=normalized,
            )
        if root == "inputs":
            return self._walk(self.inputs, segments, reference=normalized)
        if root == "node_inputs":
            return self._walk(self.node_inputs, segments, reference=normalized)
        raise TemplateResolutionError(
            normalized,
            reason="unknown_root",
            details={"root": root},
        )

    def get_node_output(self, node_id: str) -> Any:
        """Return a completed node's output or raise a structured error."""

        reference = f"nodes.{node_id}.output"
        if not any(node.id == node_id for node in self.workflow.nodes):
            raise TemplateResolutionError(
                reference,
                reason="node_not_found",
                details={"node_id": node_id},
            )
        if node_id not in self.node_outputs:
            raise TemplateResolutionError(
                reference,
                reason="node_output_unavailable",
                details={"node_id": node_id},
            )
        return self.node_outputs[node_id]

    @staticmethod
    def _walk(
        current: Any,
        segments: Sequence[str],
        *,
        reference: str,
    ) -> Any:
        for segment in segments:
            if isinstance(current, Mapping):
                if segment not in current:
                    raise TemplateResolutionError(
                        reference,
                        reason="missing_field",
                        details={"segment": segment},
                    )
                current = current[segment]
                continue
            if isinstance(current, Sequence) and not isinstance(
                current, (str, bytes, bytearray)
            ):
                if not segment.isdigit():
                    raise TemplateResolutionError(
                        reference,
                        reason="invalid_index",
                        details={"segment": segment},
                    )
                index = int(segment)
                if index >= len(current):
                    raise TemplateResolutionError(
                        reference,
                        reason="index_out_of_range",
                        details={"segment": segment, "length": len(current)},
                    )
                current = current[index]
                continue
            raise TemplateResolutionError(
                reference,
                reason="not_traversable",
                details={"segment": segment, "value_type": type(current).__name__},
            )
        return current

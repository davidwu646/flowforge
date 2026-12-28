"""Portable JSON bundles for moving FlowForge workflow definitions."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .domain.errors import FlowForgeError
from .domain.models import WorkflowDefinition

BUNDLE_FORMAT = "flowforge.portability.bundle"
BUNDLE_SCHEMA_VERSION = 1
MAX_BUNDLE_BYTES = 10 * 1024 * 1024
_BUNDLE_FIELDS = frozenset({"format", "schema_version", "exported_at", "workflows"})


class PortabilityError(FlowForgeError):
    """Base class for workflow portability failures."""

    code = "PORTABILITY_ERROR"


class PortabilityFormatError(PortabilityError):
    """Raised when a bundle does not match the supported JSON envelope."""

    code = "PORTABILITY_FORMAT_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if code is not None:
            self.code = code
        super().__init__(message, details=details)


class PortabilityLimitError(PortabilityError):
    """Raised when a bundle exceeds the configured safety limit."""

    code = "PORTABILITY_LIMIT_EXCEEDED"


class PortabilityIOError(PortabilityError):
    """Raised when a bundle cannot be read or written safely."""

    code = "PORTABILITY_IO_ERROR"


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {value}")


def _format_timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise PortabilityFormatError(
            "Bundle exported_at must be an ISO-8601 timestamp string",
            details={"field": "exported_at"},
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise PortabilityFormatError(
            "Bundle exported_at is not a valid ISO-8601 timestamp",
            details={"field": "exported_at"},
        ) from error
    if parsed.tzinfo is None:
        raise PortabilityFormatError(
            "Bundle exported_at must include a timezone offset",
            details={"field": "exported_at"},
        )
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class PortabilityBundle:
    """Validated immutable bundle containing workflow definitions only."""

    workflows: tuple[WorkflowDefinition, ...]
    exported_at: datetime
    format: str = BUNDLE_FORMAT
    schema_version: int = BUNDLE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.format != BUNDLE_FORMAT:
            raise PortabilityFormatError(
                "Unsupported portability bundle format",
                details={"field": "format", "value": str(self.format)},
            )
        if isinstance(self.schema_version, bool) or (
            self.schema_version != BUNDLE_SCHEMA_VERSION
        ):
            raise PortabilityFormatError(
                "Unsupported portability bundle schema version",
                details={
                    "field": "schema_version",
                    "supported": BUNDLE_SCHEMA_VERSION,
                    "value": self.schema_version,
                },
            )
        if not isinstance(self.exported_at, datetime):
            raise PortabilityFormatError(
                "Bundle exported_at must be a datetime",
                details={"field": "exported_at"},
            )
        if isinstance(self.workflows, (str, bytes, bytearray)):
            raise PortabilityFormatError("Bundle workflows must be a sequence")
        try:
            workflows = tuple(self.workflows)
        except TypeError as error:
            raise PortabilityFormatError("Bundle workflows must be a sequence") from error
        seen: set[str] = set()
        for index, workflow in enumerate(workflows):
            if not isinstance(workflow, WorkflowDefinition):
                raise PortabilityFormatError(
                    f"Bundle workflow #{index} must be a WorkflowDefinition",
                    details={"field": f"workflows[{index}]"},
                )
            if workflow.id in seen:
                raise PortabilityFormatError(
                    f"Bundle contains duplicate workflow id {workflow.id!r}",
                    code="DUPLICATE_BUNDLE_WORKFLOW",
                    details={"workflow_id": workflow.id},
                )
            seen.add(workflow.id)
        object.__setattr__(self, "workflows", workflows)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the bundle to JSON-compatible primitives."""

        return {
            "format": self.format,
            "schema_version": self.schema_version,
            "exported_at": _format_timestamp(self.exported_at),
            "workflows": [workflow.to_dict() for workflow in self.workflows],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PortabilityBundle:
        """Deserialize and validate a portability bundle."""

        if not isinstance(payload, Mapping):
            raise PortabilityFormatError("Portability bundle must be a JSON object")
        unknown = sorted(str(key) for key in set(payload) - _BUNDLE_FIELDS)
        if unknown:
            raise PortabilityFormatError(
                "Portability bundle contains unknown fields",
                details={"unknown_fields": unknown},
            )
        missing = sorted(_BUNDLE_FIELDS - set(payload))
        if missing:
            raise PortabilityFormatError(
                "Portability bundle is missing required fields",
                details={"missing_fields": missing},
            )
        if payload.get("format") != BUNDLE_FORMAT:
            raise PortabilityFormatError(
                "Unsupported portability bundle format",
                details={"field": "format", "value": str(payload.get("format"))},
            )
        version = payload.get("schema_version")
        if isinstance(version, bool) or version != BUNDLE_SCHEMA_VERSION:
            raise PortabilityFormatError(
                "Unsupported portability bundle schema version",
                details={
                    "field": "schema_version",
                    "supported": BUNDLE_SCHEMA_VERSION,
                    "value": version,
                },
            )
        raw_workflows = payload.get("workflows")
        if isinstance(raw_workflows, (str, bytes, bytearray)) or not isinstance(
            raw_workflows,
            Sequence,
        ):
            raise PortabilityFormatError(
                "Bundle workflows must be a JSON array",
                details={"field": "workflows"},
            )
        workflows: list[WorkflowDefinition] = []
        for index, raw_workflow in enumerate(raw_workflows):
            if not isinstance(raw_workflow, Mapping):
                raise PortabilityFormatError(
                    f"Bundle workflow #{index} must be a JSON object",
                    details={"field": f"workflows[{index}]"},
                )
            try:
                workflows.append(WorkflowDefinition.from_dict(raw_workflow))
            except FlowForgeError as error:
                raise PortabilityFormatError(
                    error.message,
                    code=error.code,
                    details={
                        **dict(error.details),
                        "bundle_workflow_index": index,
                    },
                ) from error
        return cls(
            workflows=tuple(workflows),
            exported_at=_parse_timestamp(payload.get("exported_at")),
        )


def create_bundle(
    workflows: Iterable[WorkflowDefinition],
    *,
    exported_at: datetime | None = None,
) -> PortabilityBundle:
    """Create a deterministic bundle from workflow definitions."""

    items = tuple(workflows)
    for index, workflow in enumerate(items):
        if not isinstance(workflow, WorkflowDefinition):
            raise PortabilityFormatError(
                f"Bundle workflow #{index} must be a WorkflowDefinition",
                details={"field": f"workflows[{index}]"},
            )
    ordered = tuple(sorted(items, key=lambda workflow: workflow.id))
    return PortabilityBundle(
        workflows=ordered,
        exported_at=exported_at or datetime.now(timezone.utc),
    )


def bundle_to_json(bundle: PortabilityBundle) -> str:
    """Render a bundle as pretty-printed, strict JSON."""

    return json.dumps(
        bundle.to_dict(),
        ensure_ascii=False,
        indent=2,
        allow_nan=False,
    )


def bundle_from_json(text: str) -> PortabilityBundle:
    """Parse a bundle from JSON text with size and constant safeguards."""

    if not isinstance(text, str):
        raise PortabilityFormatError("Portability bundle payload must be text")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeError as error:
        raise PortabilityFormatError("Portability bundle must be valid UTF-8 text") from error
    if size > MAX_BUNDLE_BYTES:
        raise PortabilityLimitError(
            "Portability bundle exceeds the maximum supported size",
            details={"max_bytes": MAX_BUNDLE_BYTES},
        )
    try:
        payload = json.loads(text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as error:
        raise PortabilityFormatError(
            f"Portability bundle contains invalid JSON: {error}"
        ) from error
    if not isinstance(payload, Mapping):
        raise PortabilityFormatError("Portability bundle must be a JSON object")
    return PortabilityBundle.from_dict(payload)


def read_bundle(path: str | Path) -> PortabilityBundle:
    """Read and validate a bundle from disk without unbounded allocation."""

    bundle_path = Path(path)
    try:
        if bundle_path.stat().st_size > MAX_BUNDLE_BYTES:
            raise PortabilityLimitError(
                "Portability bundle exceeds the maximum supported size",
                details={"max_bytes": MAX_BUNDLE_BYTES, "path": str(bundle_path)},
            )
        text = bundle_path.read_text(encoding="utf-8")
    except PortabilityLimitError:
        raise
    except (OSError, UnicodeError) as error:
        reason = getattr(error, "strerror", None) or str(error)
        raise PortabilityIOError(
            f"Unable to read portability bundle: {reason}",
            details={"operation": "read", "path": str(bundle_path)},
        ) from error
    return bundle_from_json(text)


def write_bundle(bundle: PortabilityBundle, path: str | Path) -> None:
    """Atomically write a bundle to disk with restrictive file permissions."""

    destination = Path(path)
    payload = f"{bundle_to_json(bundle)}\n"
    if len(payload.encode("utf-8")) > MAX_BUNDLE_BYTES:
        raise PortabilityLimitError(
            "Portability bundle exceeds the maximum supported size",
            details={"max_bytes": MAX_BUNDLE_BYTES, "path": str(destination)},
        )
    temporary_path: Path | None = None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, destination)
    except OSError as error:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        reason = getattr(error, "strerror", None) or "I/O error"
        raise PortabilityIOError(
            f"Unable to write portability bundle: {reason}",
            details={"operation": "write", "path": str(destination)},
        ) from error


__all__ = [
    "BUNDLE_FORMAT",
    "BUNDLE_SCHEMA_VERSION",
    "MAX_BUNDLE_BYTES",
    "PortabilityBundle",
    "PortabilityError",
    "PortabilityFormatError",
    "PortabilityIOError",
    "PortabilityLimitError",
    "bundle_from_json",
    "bundle_to_json",
    "create_bundle",
    "read_bundle",
    "write_bundle",
]

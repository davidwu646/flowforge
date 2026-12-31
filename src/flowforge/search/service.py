"""Workflow metadata indexing and incremental search service."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any

from .errors import SearchValidationError
from .index import (
    Filter,
    IndexStats,
    InvertedIndex,
    SearchDocument,
    SearchHit,
    SearchResult,
    _json_safe,
    coerce_timestamp,
)


@dataclass(frozen=True, slots=True)
class SyncResult:
    """Counts produced by a workflow synchronization pass."""

    created: int = 0
    updated: int = 0
    unchanged: int = 0
    deleted: int = 0

    @property
    def upserted(self) -> int:
        return self.created + self.updated

    @property
    def changed(self) -> int:
        return self.upserted + self.deleted

    def to_dict(self) -> dict[str, int]:
        return {
            "created": self.created,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "deleted": self.deleted,
            "upserted": self.upserted,
        }


@dataclass(frozen=True, slots=True)
class WorkflowSearchService:
    """Index workflow metadata and node/config terms with incremental updates."""

    index: InvertedIndex = field(default_factory=InvertedIndex)
    clock: Any = None

    def __post_init__(self) -> None:
        if not isinstance(self.index, InvertedIndex):
            raise SearchValidationError("index must be an InvertedIndex")

    @property
    def document_count(self) -> int:
        return self.index.document_count

    @property
    def document_ids(self) -> tuple[str, ...]:
        return self.index.document_ids

    def get(self, workflow_id: str) -> SearchDocument | None:
        return self.index.get(workflow_id)

    def upsert(self, workflow: Any) -> str:
        """Index or update one workflow and return created/updated/unchanged."""

        workflow_id, fields, explicit_timestamp = self._extract_workflow(workflow)
        existing = self.index.get(workflow_id)
        if existing is None:
            timestamp = (
                coerce_timestamp(explicit_timestamp)
                if explicit_timestamp is not None
                else self._clock_timestamp()
            )
            fields.setdefault("updated_at", self._iso_timestamp(timestamp))
            fields.setdefault("created_at", fields["updated_at"])
            document = SearchDocument(workflow_id, fields, timestamp=timestamp)
            self.index.add(document)
            return "created"

        if explicit_timestamp is None:
            existing_content = {
                key: value
                for key, value in existing.fields.items()
                if key not in {"created_at", "updated_at"}
            }
            if self._fingerprint(existing_content) == self._fingerprint(fields):
                return "unchanged"
            timestamp = self._clock_timestamp()
            fields["updated_at"] = self._iso_timestamp(timestamp)
            fields["created_at"] = existing.fields.get("created_at") or fields["updated_at"]
        else:
            timestamp = coerce_timestamp(explicit_timestamp)
            fields.setdefault("updated_at", self._iso_timestamp(timestamp))
            fields.setdefault(
                "created_at",
                existing.fields.get("created_at") or fields["updated_at"],
            )
            if (
                self._fingerprint(existing.fields) == self._fingerprint(fields)
                and existing.timestamp == timestamp
            ):
                return "unchanged"

        document = SearchDocument(workflow_id, fields, timestamp=timestamp)
        self.index.update(document)
        return "updated"

    def index_workflow(self, workflow: Any) -> str:
        return self.upsert(workflow)

    def delete(self, workflow_id: str) -> bool:
        """Delete a workflow from the index."""

        return self.index.remove(workflow_id)

    remove = delete

    def sync(
        self,
        workflows: Iterable[Any],
        *,
        delete_missing: bool = False,
    ) -> SyncResult:
        """Incrementally upsert workflows and optionally delete stale entries."""

        existing_ids = set(self.index.document_ids)
        seen: set[str] = set()
        created = updated = unchanged = deleted = 0
        for workflow in workflows:
            workflow_id, _, _ = self._extract_workflow(workflow)
            seen.add(workflow_id)
            action = self.upsert(workflow)
            if action == "created":
                created += 1
            elif action == "updated":
                updated += 1
            else:
                unchanged += 1
        if delete_missing:
            for workflow_id in sorted(existing_ids - seen):
                if self.index.remove(workflow_id):
                    deleted += 1
        return SyncResult(
            created=created,
            updated=updated,
            unchanged=unchanged,
            deleted=deleted,
        )

    def rebuild(self, workflows: Iterable[Any]) -> SyncResult:
        """Replace the index contents with the supplied workflow collection."""

        self.index.clear()
        return self.sync(workflows)

    def search(
        self,
        query: str = "",
        *,
        filters: Any = None,
        sort: str = "relevance",
        page: int = 1,
        page_size: int | None = None,
        highlight: bool = True,
        highlight_fields: Iterable[str] | None = None,
        context_chars: int = 60,
        max_fragments: int = 3,
        search_fields: Iterable[str] | None = None,
    ) -> SearchResult:
        """Search indexed workflows and return paginated SearchHit objects."""

        return self.index.search(
            query,
            filters=filters,
            sort=sort,
            page=page,
            page_size=page_size,
            highlight=highlight,
            highlight_fields=highlight_fields,
            context_chars=context_chars,
            max_fragments=max_fragments,
            search_fields=search_fields,
        )

    def suggest(self, prefix: str, limit: int = 10) -> tuple[str, ...]:
        """Suggest indexed workflow terms ranked by frequency."""

        return self.index.suggest(prefix, limit=limit)

    def stats(self) -> IndexStats:
        return self.index.stats()

    def _extract_workflow(
        self,
        workflow: Any,
    ) -> tuple[str, dict[str, Any], Any]:
        mapping = workflow if isinstance(workflow, Mapping) else None
        workflow_id = self._get_value(mapping, workflow, "id")
        if workflow_id is None:
            workflow_id = self._get_value(mapping, workflow, "workflow_id")
        if not isinstance(workflow_id, str) or not workflow_id.strip():
            raise SearchValidationError("workflow must have a non-empty string id")
        workflow_id = workflow_id.strip()

        name = self._get_value(mapping, workflow, "name") or ""
        title = self._get_value(mapping, workflow, "title")
        if title is None or title == "":
            title = name or workflow_id
        description = self._get_value(mapping, workflow, "description") or ""
        extra_body = self._get_value(mapping, workflow, "body")
        metadata_value = self._get_value(mapping, workflow, "metadata")
        metadata = dict(metadata_value) if isinstance(metadata_value, Mapping) else {}

        raw_tags = self._get_value(mapping, workflow, "tags")
        if raw_tags is None:
            raw_tags = metadata.get("tags", [])
        tags = self._normalize_tags(raw_tags)

        nodes = self._get_value(mapping, workflow, "nodes")
        if nodes is None and mapping is not None:
            definition = mapping.get("definition")
            if isinstance(definition, Mapping):
                nodes = definition.get("nodes")
        nodes = list(nodes) if isinstance(nodes, (list, tuple)) else []
        node_summaries: list[dict[str, Any]] = []
        node_lines: list[str] = []
        config_keys: set[str] = set()
        for raw_node in nodes:
            node = self._node_summary(raw_node)
            node_summaries.append(node)
            node_config_keys = node["config_keys"]
            config_keys.update(node_config_keys)
            line_parts = [
                str(node.get("label") or ""),
                str(node.get("type") or ""),
                " ".join(node_config_keys),
            ]
            node_line = " ".join(part for part in line_parts if part).strip()
            if node_line:
                node_lines.append(node_line)

        body_parts: list[str] = []
        if description:
            body_parts.append(str(description))
        if isinstance(extra_body, str) and extra_body:
            body_parts.append(extra_body)
        body_parts.extend(node_lines)
        body = "\n".join(body_parts)

        version = self._get_value(mapping, workflow, "version") or "1"
        status = self._get_value(mapping, workflow, "status")
        if status is None:
            status = metadata.get("status")
        owner = self._get_value(mapping, workflow, "owner")
        if owner is None:
            owner = metadata.get("owner")

        fields: dict[str, Any] = {
            "id": workflow_id,
            "title": str(title),
            "name": str(name or title),
            "description": str(description),
            "body": body,
            "tags": tags,
            "version": version,
            "node_count": len(nodes),
            "nodes": node_summaries,
            "config_keys": sorted(config_keys),
            "metadata": dict(metadata),
        }
        if status is not None:
            fields["status"] = status
        if owner is not None:
            fields["owner"] = owner
        if mapping is not None:
            for key, value in mapping.items():
                if key in {"nodes", "edges", "groups", "definition", "body", "title", "name", "tags", "description", "id", "workflow_id", "version", "status", "owner", "metadata"}:
                    continue
                fields[key] = value
        for key, value in metadata.items():
            fields.setdefault(key, value)

        explicit_timestamp = None
        for key in ("updated_at", "updated", "timestamp", "created_at", "created"):
            candidate = self._get_value(mapping, workflow, key)
            if candidate is not None:
                explicit_timestamp = candidate
                if key not in fields:
                    fields[key] = candidate
                break
        return workflow_id, fields, explicit_timestamp

    def _node_summary(self, raw_node: Any) -> dict[str, Any]:
        mapping = raw_node if isinstance(raw_node, Mapping) else None
        node_id = self._get_value(mapping, raw_node, "id") or ""
        label = self._get_value(mapping, raw_node, "label")
        if label is None or label == "":
            label = self._get_value(mapping, raw_node, "name") or ""
        node_type = self._get_value(mapping, raw_node, "type") or ""
        config = self._get_value(mapping, raw_node, "config")
        keys = sorted(self._collect_config_keys(config)) if isinstance(config, Mapping) else []
        return {
            "id": str(node_id),
            "label": str(label),
            "type": str(node_type),
            "config_keys": keys,
        }

    def _collect_config_keys(
        self,
        config: Mapping[str, Any],
        *,
        prefix: str = "",
        depth: int = 0,
    ) -> set[str]:
        if depth > 8:
            return set()
        keys: set[str] = set()
        for key, value in config.items():
            text = str(key)
            qualified = f"{prefix}.{text}" if prefix else text
            keys.add(text)
            keys.add(qualified)
            if isinstance(value, Mapping):
                keys.update(
                    self._collect_config_keys(
                        value,
                        prefix=qualified,
                        depth=depth + 1,
                    )
                )
        return keys

    def _normalize_tags(self, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            if not value.strip():
                return []
            if "," in value:
                return [part.strip() for part in value.split(",") if part.strip()]
            return [value.strip()]
        if isinstance(value, (set, frozenset)):
            return sorted(str(item) for item in value if str(item).strip())
        if isinstance(value, (list, tuple)):
            return [str(item) for item in value if item is not None and str(item).strip()]
        return [str(value)]

    @staticmethod
    def _get_value(
        mapping: Mapping[str, Any] | None,
        target: Any,
        name: str,
    ) -> Any:
        if mapping is not None:
            return mapping.get(name)
        return getattr(target, name, None)

    def _clock_timestamp(self) -> float:
        if self.clock is None:
            return datetime.now(timezone.utc).timestamp()
        source = self.clock
        if callable(source):
            value = source()
        elif hasattr(source, "now"):
            now = source.now
            value = now() if callable(now) else now
        else:
            raise SearchValidationError("clock must be callable or expose now()")
        timestamp = coerce_timestamp(value)
        if timestamp is None:
            raise SearchValidationError("clock returned an empty timestamp")
        return timestamp

    @staticmethod
    def _iso_timestamp(timestamp: float) -> str:
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()

    @staticmethod
    def _fingerprint(fields: Mapping[str, Any]) -> str:
        canonical = json.dumps(
            _json_safe(dict(fields)),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

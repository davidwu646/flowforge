"""Thread-safe in-memory registry for versioned workflow templates."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from threading import RLock
from types import MappingProxyType
from typing import Any, Final, overload

from .errors import (
    TemplateConflictError,
    TemplateDeletionError,
    TemplateNotFoundError,
    TemplateValidationError,
    TemplateVersionNotFoundError,
)
from .models import WorkflowTemplate, utc_now, version_sort_key

DEFAULT_PAGE_SIZE: Final = 50
MAX_PAGE_SIZE: Final = 200


@dataclass(frozen=True, slots=True)
class TemplatePage(Sequence[WorkflowTemplate]):
    """One deterministic page of registry search results."""

    items: tuple[WorkflowTemplate, ...]
    total: int
    offset: int = 0
    limit: int = DEFAULT_PAGE_SIZE

    @property
    def has_more(self) -> bool:
        """Return whether more matching templates follow this page."""

        return self.offset + len(self.items) < self.total

    @property
    def next_offset(self) -> int | None:
        """Return the next offset, or ``None`` at the end of the result set."""

        return self.offset + len(self.items) if self.has_more else None

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self) -> Iterator[WorkflowTemplate]:
        return iter(self.items)

    @overload
    def __getitem__(self, index: int) -> WorkflowTemplate: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[WorkflowTemplate, ...]: ...

    def __getitem__(self, index: int | slice) -> WorkflowTemplate | tuple[WorkflowTemplate, ...]:
        return self.items[index]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible page representation."""

        return {
            "items": [template.to_dict() for template in self.items],
            "total": self.total,
            "offset": self.offset,
            "limit": self.limit,
            "has_more": self.has_more,
            "next_offset": self.next_offset,
        }


@dataclass(frozen=True, slots=True)
class TemplateRegistryStats:
    """Aggregate registry statistics at one point in time."""

    total_versions: int
    template_ids: int
    stable_versions: int
    prerelease_versions: int
    draft_versions: int
    deprecated_versions: int
    categories: Mapping[str, int]
    tags: Mapping[str, int]

    def __post_init__(self) -> None:
        object.__setattr__(self, "categories", MappingProxyType(dict(self.categories)))
        object.__setattr__(self, "tags", MappingProxyType(dict(self.tags)))

    @property
    def total(self) -> int:
        """Alias for :attr:`total_versions`."""

        return self.total_versions

    @property
    def drafts(self) -> int:
        """Alias for :attr:`draft_versions`."""

        return self.draft_versions

    @property
    def deprecated(self) -> int:
        """Alias for :attr:`deprecated_versions`."""

        return self.deprecated_versions

    @property
    def prereleases(self) -> int:
        """Alias for :attr:`prerelease_versions`."""

        return self.prerelease_versions

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible statistics mapping."""

        return {
            "total_versions": self.total_versions,
            "template_ids": self.template_ids,
            "stable_versions": self.stable_versions,
            "prerelease_versions": self.prerelease_versions,
            "draft_versions": self.draft_versions,
            "deprecated_versions": self.deprecated_versions,
            "categories": dict(self.categories),
            "tags": dict(self.tags),
        }


def _latest_template(candidates: list[WorkflowTemplate]) -> WorkflowTemplate:
    return max(candidates, key=lambda item: (version_sort_key(item.version), item.version))


def _validate_page(offset: object, limit: object) -> tuple[int, int]:
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise TemplateValidationError(
            "offset must be a non-negative integer", field="offset", reason="invalid_pagination"
        )
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE_SIZE:
        raise TemplateValidationError(
            f"limit must be an integer between 1 and {MAX_PAGE_SIZE}",
            field="limit",
            reason="invalid_pagination",
        )
    return offset, limit


def _optional_filter_text(value: object, *, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TemplateValidationError(f"{field_name} must be a string or None", field=field_name)
    normalized = value.strip().casefold()
    return normalized or None


def _require_bool(value: object, *, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise TemplateValidationError(f"{field_name} must be a boolean", field=field_name)
    return value


class TemplateRegistry:
    """Concurrency-safe registry of immutable ``(template_id, version)`` records."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._versions: dict[str, dict[str, WorkflowTemplate]] = {}

    def publish(self, template: WorkflowTemplate) -> WorkflowTemplate:
        """Publish a template or return the existing immutable record idempotently."""

        if not isinstance(template, WorkflowTemplate):
            raise TemplateValidationError(
                "TemplateRegistry.publish expects a WorkflowTemplate",
                field="template",
                reason="invalid_type",
            )
        with self._lock:
            versions = self._versions.setdefault(template.template_id, {})
            existing = versions.get(template.version)
            if existing is not None:
                if existing.checksum != template.checksum:
                    raise TemplateConflictError(
                        template.template_id,
                        template.version,
                        existing_checksum=existing.checksum,
                        new_checksum=template.checksum,
                    )
                return existing
            versions[template.version] = template
            return template

    register = publish

    def get(
        self,
        template_id: str,
        version: str | None = None,
        *,
        stable_only: bool = False,
    ) -> WorkflowTemplate:
        """Return a specific version or the latest version when omitted."""

        _require_bool(stable_only, field_name="stable_only")
        if version is None:
            return self.get_latest(template_id, stable_only=stable_only)
        return self.get_version(template_id, version)

    def get_version(self, template_id: str, version: str) -> WorkflowTemplate:
        """Return one exact published template version."""

        if not isinstance(version, str) or not version:
            raise TemplateValidationError("version must be a non-empty string", field="version")
        with self._lock:
            template = self._versions.get(template_id, {}).get(version)
            if template is None:
                raise TemplateVersionNotFoundError(template_id, version)
            return template

    def get_latest(self, template_id: str, *, stable_only: bool = False) -> WorkflowTemplate:
        """Return the newest version, optionally excluding prerelease suffixes."""

        _require_bool(stable_only, field_name="stable_only")
        with self._lock:
            versions = self._versions.get(template_id)
            if not versions:
                raise TemplateNotFoundError(template_id)
            candidates = list(versions.values())
            if stable_only:
                candidates = [item for item in candidates if not item.is_prerelease]
                if not candidates:
                    raise TemplateVersionNotFoundError(
                        template_id, "<latest-stable>", reason="stable_version_not_found"
                    )
            return _latest_template(candidates)

    def get_latest_stable(self, template_id: str) -> WorkflowTemplate:
        """Return the newest version without a prerelease suffix."""

        return self.get_latest(template_id, stable_only=True)

    def list_versions(self, template_id: str) -> list[WorkflowTemplate]:
        """Return all versions for one template ID, newest first."""

        with self._lock:
            versions = list(self._versions.get(template_id, {}).values())
        return sorted(versions, key=lambda item: (version_sort_key(item.version), item.version), reverse=True)

    def list(
        self,
        *,
        tag: str | None = None,
        category: str | None = None,
        text: str | None = None,
        include_deprecated: bool = True,
        include_prerelease: bool = True,
        latest_only: bool = False,
        offset: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
    ) -> TemplatePage:
        """Search and paginate registered template versions."""

        normalized_tag = _optional_filter_text(tag, field_name="tag")
        normalized_category = _optional_filter_text(category, field_name="category")
        normalized_text = _optional_filter_text(text, field_name="text")
        _require_bool(include_deprecated, field_name="include_deprecated")
        _require_bool(include_prerelease, field_name="include_prerelease")
        _require_bool(latest_only, field_name="latest_only")
        normalized_offset, normalized_limit = _validate_page(offset, limit)

        with self._lock:
            snapshot = [item for versions in self._versions.values() for item in versions.values()]

        matches: dict[str, list[WorkflowTemplate]] = {}
        for template in snapshot:
            if not include_deprecated and template.deprecated:
                continue
            if not include_prerelease and template.is_prerelease:
                continue
            if normalized_tag is not None and normalized_tag not in template.tags:
                continue
            if normalized_category is not None and template.category != normalized_category:
                continue
            if normalized_text is not None:
                haystack = " ".join(
                    (
                        template.template_id,
                        template.name,
                        template.description,
                        template.category,
                        template.author,
                        template.version,
                        *template.tags,
                    )
                ).casefold()
                if normalized_text not in haystack:
                    continue
            matches.setdefault(template.template_id, []).append(template)

        ordered: list[WorkflowTemplate] = []
        for template_id in sorted(matches):
            versions = sorted(
                matches[template_id],
                key=lambda item: (version_sort_key(item.version), item.version),
                reverse=True,
            )
            ordered.extend(versions[:1] if latest_only else versions)
        total = len(ordered)
        items = tuple(ordered[normalized_offset : normalized_offset + normalized_limit])
        return TemplatePage(
            items=items,
            total=total,
            offset=normalized_offset,
            limit=normalized_limit,
        )

    def search(self, **filters: Any) -> TemplatePage:
        """Alias for :meth:`list` using keyword filters."""

        return self.list(**filters)

    list_templates = list
    search_templates = search

    def deprecate(self, template_id: str, version: str | None = None) -> WorkflowTemplate:
        """Mark a version deprecated, preserving its definition and checksum."""

        with self._lock:
            if version is None:
                existing = self.get_latest(template_id)
            else:
                existing = self.get_version(template_id, version)
            if existing.deprecated:
                return existing
            now = utc_now()
            updated = now if now >= existing.updated else existing.updated  # type: ignore[operator]
            deprecated = replace(
                existing,
                deprecated=True,
                updated=updated,
                checksum=existing.checksum,
            )
            self._versions[template_id][existing.version] = deprecated
            return deprecated

    def delete(self, template_id: str, version: str | None = None) -> WorkflowTemplate:
        """Delete a draft version; non-draft immutable versions are never removed."""

        with self._lock:
            versions = self._versions.get(template_id)
            if not versions:
                raise TemplateNotFoundError(template_id)
            if version is None:
                target = _latest_template(list(versions.values()))
                selected_version = target.version
            else:
                selected_version = version
                target = versions.get(version)  # type: ignore[assignment]
                if target is None:
                    raise TemplateVersionNotFoundError(template_id, selected_version)
            if not target.draft:
                raise TemplateDeletionError(template_id, selected_version)
            del versions[selected_version]
            if not versions:
                del self._versions[template_id]
            return target

    delete_draft = delete

    def stats(self) -> TemplateRegistryStats:
        """Return a consistent snapshot of registry counts and facets."""

        with self._lock:
            snapshot = [item for versions in self._versions.values() for item in versions.values()]
            template_ids = len(self._versions)
        categories: dict[str, int] = {}
        tags: dict[str, int] = {}
        prereleases = drafts = deprecated = 0
        for template in snapshot:
            categories[template.category] = categories.get(template.category, 0) + 1
            for tag in template.tags:
                tags[tag] = tags.get(tag, 0) + 1
            prereleases += int(template.is_prerelease)
            drafts += int(template.draft)
            deprecated += int(template.deprecated)
        return TemplateRegistryStats(
            total_versions=len(snapshot),
            template_ids=template_ids,
            stable_versions=len(snapshot) - prereleases,
            prerelease_versions=prereleases,
            draft_versions=drafts,
            deprecated_versions=deprecated,
            categories=dict(sorted(categories.items())),
            tags=dict(sorted(tags.items())),
        )

    def __contains__(self, template_id: object) -> bool:
        with self._lock:
            return isinstance(template_id, str) and template_id in self._versions

    def __len__(self) -> int:
        with self._lock:
            return sum(len(versions) for versions in self._versions.values())


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "TemplatePage",
    "TemplateRegistry",
    "TemplateRegistryStats",
]

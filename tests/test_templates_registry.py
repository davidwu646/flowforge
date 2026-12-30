"""Tests for the thread-safe template registry."""

from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

from flowforge.templates import (
    TemplateConflictError,
    TemplateDeletionError,
    TemplateNotFoundError,
    TemplatePage,
    TemplateParameter,
    TemplateRegistry,
    TemplateValidationError,
    TemplateVersionNotFoundError,
    WorkflowTemplate,
)


def make_template(
    template_id: str = "invoice",
    version: str = "1.0.0",
    *,
    name: str | None = None,
    description: str = "Create an invoice",
    tags: list[str] | None = None,
    category: str = "finance",
    author: str = "FlowForge",
    definition: dict[str, Any] | None = None,
    deprecated: bool = False,
    draft: bool = False,
    created: datetime | str | None = None,
    updated: datetime | str | None = None,
) -> WorkflowTemplate:
    return WorkflowTemplate(
        template_id=template_id,
        name=name or f"{template_id} template",
        version=version,
        description=description,
        tags=["billing"] if tags is None else tags,
        category=category,
        author=author,
        definition={"kind": template_id, "version": version}
        if definition is None
        else definition,
        parameters=[TemplateParameter("customer", required=False)],
        deprecated=deprecated,
        draft=draft,
        created=created,
        updated=updated,
    )


class RegistryPublishAndGetTests(unittest.TestCase):
    def test_publish_and_get_specific_version(self) -> None:
        registry = TemplateRegistry()
        template = make_template()

        published = registry.publish(template)

        self.assertIs(published, template)
        self.assertIs(registry.get_version("invoice", "1.0.0"), template)
        self.assertIs(registry.get("invoice", "1.0.0"), template)
        self.assertEqual(len(registry), 1)
        self.assertIn("invoice", registry)

    def test_republish_same_checksum_is_idempotent_even_if_metadata_differs(self) -> None:
        registry = TemplateRegistry()
        first = make_template(description="Original")
        second = make_template(description="Changed metadata")

        registry.publish(first)
        result = registry.publish(second)

        self.assertIs(result, first)
        self.assertIs(registry.get_version("invoice", "1.0.0"), first)
        self.assertEqual(len(registry), 1)

    def test_republish_same_version_different_checksum_conflicts(self) -> None:
        registry = TemplateRegistry()
        first = make_template(definition={"value": 1})
        second = make_template(definition={"value": 2})
        registry.publish(first)

        with self.assertRaises(TemplateConflictError) as caught:
            registry.publish(second)

        error = caught.exception
        self.assertEqual((error.template_id, error.version), ("invoice", "1.0.0"))
        self.assertEqual(error.existing_checksum, first.checksum)
        self.assertEqual(error.new_checksum, second.checksum)
        self.assertIs(registry.get_version("invoice", "1.0.0"), first)

    def test_publish_rejects_non_template_values(self) -> None:
        registry = TemplateRegistry()
        with self.assertRaises(TemplateValidationError):
            registry.publish("not-a-template")  # type: ignore[arg-type]

    def test_get_latest_uses_version_ordering_not_lexicographic_order(self) -> None:
        registry = TemplateRegistry()
        registry.publish(make_template(version="1.9.0"))
        registry.publish(make_template(version="1.10.0"))
        registry.publish(make_template(version="1.2.0"))

        self.assertEqual(registry.get_latest("invoice").version, "1.10.0")
        self.assertEqual(registry.get("invoice").version, "1.10.0")

    def test_latest_includes_prereleases_by_default_and_can_select_stable(self) -> None:
        registry = TemplateRegistry()
        stable = make_template(version="2.0.0")
        prerelease = make_template(version="2.1.0-rc.1")
        registry.publish(stable)
        registry.publish(prerelease)

        self.assertIs(registry.get_latest("invoice"), prerelease)
        self.assertIs(registry.get_latest("invoice", stable_only=True), stable)
        self.assertIs(registry.get_latest_stable("invoice"), stable)
        self.assertIs(registry.get("invoice", stable_only=True), stable)

    def test_latest_stable_ignores_build_metadata_as_prerelease(self) -> None:
        registry = TemplateRegistry()
        registry.publish(make_template(version="2.0.0-alpha.1"))
        stable = make_template(version="2.0.0+build.7")
        registry.publish(stable)

        self.assertIs(registry.get_latest_stable("invoice"), stable)

    def test_prerelease_ordering_follows_semver_precedence(self) -> None:
        registry = TemplateRegistry()
        registry.publish(make_template(version="1.0.0-beta.2"))
        registry.publish(make_template(version="1.0.0-beta.10"))
        registry.publish(make_template(version="1.0.0-rc.1"))
        registry.publish(make_template(version="1.0.0-alpha"))

        self.assertEqual(registry.get_latest("invoice").version, "1.0.0-rc.1")
        versions = [item.version for item in registry.list_versions("invoice")]
        self.assertEqual(
            versions,
            ["1.0.0-rc.1", "1.0.0-beta.10", "1.0.0-beta.2", "1.0.0-alpha"],
        )

    def test_missing_template_and_missing_version_errors(self) -> None:
        registry = TemplateRegistry()
        registry.publish(make_template())

        with self.assertRaises(TemplateNotFoundError) as missing_id:
            registry.get("missing")
        self.assertEqual(missing_id.exception.template_id, "missing")

        with self.assertRaises(TemplateVersionNotFoundError) as missing_version:
            registry.get_version("invoice", "9.9.9")
        self.assertIsInstance(missing_version.exception, TemplateNotFoundError)
        self.assertEqual(missing_version.exception.version, "9.9.9")
        self.assertEqual(missing_version.exception.code, "TEMPLATE_VERSION_NOT_FOUND")

        with self.assertRaises(TemplateNotFoundError):
            registry.get_latest("missing")
        registry.publish(make_template("preview", "1.0.0-rc.1"))
        with self.assertRaises(TemplateVersionNotFoundError):
            registry.get_latest("preview", stable_only=True)

    def test_list_versions_returns_copies_sorted_newest_first(self) -> None:
        registry = TemplateRegistry()
        registry.publish(make_template(version="1.0.0"))
        registry.publish(make_template(version="1.2.0"))
        registry.publish(make_template(version="1.1.0"))

        versions = registry.list_versions("invoice")
        versions.clear()

        self.assertEqual(
            [item.version for item in registry.list_versions("invoice")],
            ["1.2.0", "1.1.0", "1.0.0"],
        )
        self.assertEqual(registry.list_versions("missing"), [])


class RegistrySearchAndPaginationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = TemplateRegistry()
        self.templates = [
            make_template(
                "invoice",
                "1.0.0",
                name="Basic Invoice",
                description="Billing document",
                tags=["billing", "sales"],
                category="finance",
                author="Ada",
            ),
            make_template(
                "invoice",
                "2.0.0",
                name="Advanced Invoice",
                description="Billing document with tax",
                tags=["billing", "tax", "sales"],
                category="finance",
                author="Ada",
            ),
            make_template(
                "lead-routing",
                "1.0.0",
                name="Lead Routing",
                description="Route CRM leads",
                tags=["crm", "sales"],
                category="sales-ops",
                author="Grace",
            ),
            make_template(
                "legacy-sync",
                "1.0.0",
                name="Legacy Sync",
                description="Deprecated billing sync",
                tags=["billing", "legacy"],
                category="finance",
                author="Linus",
                deprecated=True,
            ),
            make_template(
                "preview-flow",
                "3.0.0-rc.1",
                name="Preview Flow",
                description="Preview release",
                tags=["preview"],
                category="labs",
                author="Ada",
            ),
        ]
        for template in self.templates:
            self.registry.publish(template)

    def test_list_orders_by_template_id_then_version_descending(self) -> None:
        page = self.registry.list()
        keys = [(item.template_id, item.version) for item in page]
        self.assertEqual(
            keys,
            [
                ("invoice", "2.0.0"),
                ("invoice", "1.0.0"),
                ("lead-routing", "1.0.0"),
                ("legacy-sync", "1.0.0"),
                ("preview-flow", "3.0.0-rc.1"),
            ],
        )
        self.assertEqual(page.total, 5)
        self.assertFalse(page.has_more)

    def test_pagination_slices_results_without_losing_total(self) -> None:
        first = self.registry.list(offset=0, limit=2)
        second = self.registry.list(offset=2, limit=2)
        tail = self.registry.list(offset=4, limit=2)

        self.assertIsInstance(first, TemplatePage)
        self.assertEqual(first.total, 5)
        self.assertEqual(len(first), 2)
        self.assertTrue(first.has_more)
        self.assertEqual(first.next_offset, 2)
        self.assertEqual(second.total, 5)
        self.assertTrue(second.has_more)
        self.assertEqual(tail.total, 5)
        self.assertFalse(tail.has_more)
        self.assertIsNone(tail.next_offset)
        self.assertEqual(first[0].template_id, "invoice")

    def test_list_filters_by_tag_and_category_case_insensitively(self) -> None:
        by_tag = self.registry.list(tag=" SALES ")
        self.assertEqual(
            [(item.template_id, item.version) for item in by_tag],
            [("invoice", "2.0.0"), ("invoice", "1.0.0"), ("lead-routing", "1.0.0")],
        )
        by_category = self.registry.list(category="FINANCE")
        self.assertEqual(len(by_category), 3)
        self.assertTrue(all(item.category == "finance" for item in by_category))

    def test_list_text_search_spans_metadata_fields(self) -> None:
        by_name = self.registry.list(text="advanced invoice")
        self.assertEqual([(item.template_id, item.version) for item in by_name], [("invoice", "2.0.0")])
        self.assertEqual(len(self.registry.list(text="grace")), 1)
        self.assertEqual(len(self.registry.list(text="crm")), 1)
        self.assertEqual(len(self.registry.list(text="sales-ops")), 1)
        self.assertEqual(len(self.registry.list(text="tax")), 1)

    def test_list_can_exclude_deprecated_and_prerelease_versions(self) -> None:
        page = self.registry.list(include_deprecated=False, include_prerelease=False)
        ids = {(item.template_id, item.version) for item in page}
        self.assertNotIn(("legacy-sync", "1.0.0"), ids)
        self.assertNotIn(("preview-flow", "3.0.0-rc.1"), ids)
        self.assertEqual(page.total, 3)

    def test_list_latest_only_returns_one_version_per_template(self) -> None:
        page = self.registry.list(latest_only=True)
        self.assertEqual(
            [(item.template_id, item.version) for item in page],
            [
                ("invoice", "2.0.0"),
                ("lead-routing", "1.0.0"),
                ("legacy-sync", "1.0.0"),
                ("preview-flow", "3.0.0-rc.1"),
            ],
        )

    def test_list_combines_filters_before_latest_selection(self) -> None:
        page = self.registry.list(tag="tax", latest_only=True)
        self.assertEqual([(item.template_id, item.version) for item in page], [("invoice", "2.0.0")])

    def test_search_is_an_alias_for_list(self) -> None:
        listed = self.registry.list(text="billing", offset=1, limit=1)
        searched = self.registry.search(text="billing", offset=1, limit=1)
        self.assertEqual(listed.to_dict(), searched.to_dict())

    def test_pagination_and_filter_argument_validation(self) -> None:
        for kwargs in (
            {"offset": -1},
            {"offset": True},
            {"limit": 0},
            {"limit": 201},
            {"limit": False},
            {"tag": 1},
            {"category": 1},
            {"text": 1},
            {"include_deprecated": "yes"},
            {"include_prerelease": 1},
            {"latest_only": "no"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(TemplateValidationError):
                    self.registry.list(**kwargs)  # type: ignore[arg-type]

    def test_page_to_dict_is_json_friendly(self) -> None:
        page = self.registry.list(limit=1)
        data = page.to_dict()
        self.assertEqual(data["total"], 5)
        self.assertEqual(data["offset"], 0)
        self.assertEqual(data["limit"], 1)
        self.assertTrue(data["has_more"])
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["template_id"], "invoice")


class RegistryMutationAndStatsTests(unittest.TestCase):
    def test_deprecate_specific_version_preserves_checksum_and_created_time(self) -> None:
        registry = TemplateRegistry()
        old = make_template(
            version="1.0.0",
            created=datetime(2026, 1, 1, tzinfo=timezone.utc),
            updated=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        registry.publish(old)

        deprecated = registry.deprecate("invoice", "1.0.0")

        self.assertTrue(deprecated.deprecated)
        self.assertEqual(deprecated.checksum, old.checksum)
        self.assertEqual(deprecated.created, old.created)
        self.assertGreaterEqual(deprecated.updated, old.updated)
        self.assertTrue(registry.get_version("invoice", "1.0.0").deprecated)
        self.assertIs(registry.deprecate("invoice", "1.0.0"), deprecated)

    def test_deprecate_defaults_to_latest_version(self) -> None:
        registry = TemplateRegistry()
        registry.publish(make_template(version="1.0.0"))
        registry.publish(make_template(version="2.0.0"))

        deprecated = registry.deprecate("invoice")

        self.assertEqual(deprecated.version, "2.0.0")
        self.assertTrue(deprecated.deprecated)
        self.assertFalse(registry.get_version("invoice", "1.0.0").deprecated)

    def test_republishing_after_deprecation_does_not_resurrect(self) -> None:
        registry = TemplateRegistry()
        original = make_template()
        registry.publish(original)
        deprecated = registry.deprecate("invoice")

        result = registry.publish(original)

        self.assertIs(result, deprecated)
        self.assertTrue(result.deprecated)

    def test_deprecate_missing_template_or_version_fails(self) -> None:
        registry = TemplateRegistry()
        with self.assertRaises(TemplateNotFoundError):
            registry.deprecate("missing")
        registry.publish(make_template())
        with self.assertRaises(TemplateVersionNotFoundError):
            registry.deprecate("invoice", "9.0.0")

    def test_delete_removes_only_draft_versions(self) -> None:
        registry = TemplateRegistry()
        stable = make_template(version="1.0.0")
        draft = make_template(version="1.1.0", draft=True)
        registry.publish(stable)
        registry.publish(draft)

        deleted = registry.delete("invoice", "1.1.0")

        self.assertIs(deleted, draft)
        self.assertIs(registry.get_latest("invoice"), stable)
        with self.assertRaises(TemplateVersionNotFoundError):
            registry.get_version("invoice", "1.1.0")

    def test_delete_removes_template_id_when_last_draft_is_deleted(self) -> None:
        registry = TemplateRegistry()
        draft = make_template(draft=True)
        registry.publish(draft)

        registry.delete("invoice", "1.0.0")

        self.assertNotIn("invoice", registry)
        self.assertEqual(len(registry), 0)

    def test_delete_rejects_non_draft_and_missing_versions(self) -> None:
        registry = TemplateRegistry()
        registry.publish(make_template())

        with self.assertRaises(TemplateDeletionError) as caught:
            registry.delete("invoice", "1.0.0")
        self.assertEqual(caught.exception.template_id, "invoice")
        self.assertEqual(caught.exception.version, "1.0.0")
        self.assertIn("invoice", registry)

        with self.assertRaises(TemplateVersionNotFoundError):
            registry.delete("invoice", "9.0.0")
        with self.assertRaises(TemplateNotFoundError):
            registry.delete("missing", "1.0.0")

    def test_stats_reports_versions_quality_flags_and_facets(self) -> None:
        registry = TemplateRegistry()
        registry.publish(make_template("invoice", "1.0.0", tags=["billing"], category="finance"))
        registry.publish(make_template("invoice", "2.0.0-rc.1", tags=["billing", "tax"], category="finance"))
        registry.publish(make_template("draft", "0.1.0", tags=["draft"], category="labs", draft=True))
        registry.publish(
            make_template("legacy", "1.0.0", tags=["legacy"], category="finance", deprecated=True)
        )

        stats = registry.stats()

        self.assertEqual(stats.total_versions, 4)
        self.assertEqual(stats.template_ids, 3)
        self.assertEqual(stats.stable_versions, 3)
        self.assertEqual(stats.prerelease_versions, 1)
        self.assertEqual(stats.draft_versions, 1)
        self.assertEqual(stats.deprecated_versions, 1)
        self.assertEqual(dict(stats.categories), {"finance": 3, "labs": 1})
        self.assertEqual(dict(stats.tags), {"billing": 2, "tax": 1, "draft": 1, "legacy": 1})
        self.assertEqual(stats.total, 4)
        data = stats.to_dict()
        self.assertEqual(data["total_versions"], 4)
        self.assertEqual(data["categories"]["finance"], 3)

    def test_stats_snapshot_is_mutation_safe(self) -> None:
        registry = TemplateRegistry()
        registry.publish(make_template())
        stats = registry.stats()
        with self.assertRaises(TypeError):
            stats.categories["finance"] = 99  # type: ignore[index]
        with self.assertRaises(TypeError):
            stats.tags["billing"] = 99  # type: ignore[index]


class RegistryConcurrencyTests(unittest.TestCase):
    def test_concurrent_same_template_publish_is_idempotent(self) -> None:
        registry = TemplateRegistry()
        template = make_template()

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(lambda _: registry.publish(template), range(32)))

        self.assertTrue(all(result is template for result in results))
        self.assertEqual(len(registry), 1)

    def test_concurrent_conflicting_publish_has_exactly_one_winner(self) -> None:
        registry = TemplateRegistry()
        candidates = [make_template(definition={"value": index}) for index in range(12)]

        def publish(candidate: WorkflowTemplate) -> tuple[str, str | None]:
            try:
                return ("ok", registry.publish(candidate).checksum)
            except TemplateConflictError as exc:
                return ("conflict", exc.new_checksum)

        with ThreadPoolExecutor(max_workers=12) as executor:
            outcomes = list(executor.map(publish, candidates))

        successes = [checksum for status, checksum in outcomes if status == "ok"]
        conflicts = [checksum for status, checksum in outcomes if status == "conflict"]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(conflicts), 11)
        self.assertEqual(registry.get_version("invoice", "1.0.0").checksum, successes[0])

    def test_concurrent_reads_and_writes_remain_consistent(self) -> None:
        registry = TemplateRegistry()
        for version_number in range(1, 11):
            registry.publish(make_template(version=f"1.{version_number}.0"))

        def read_many(_: int) -> tuple[int, str]:
            page = registry.list(limit=200)
            latest = registry.get_latest("invoice")
            return page.total, latest.version

        def write_one(version_number: int) -> None:
            registry.publish(make_template(version=f"2.{version_number}.0"))

        with ThreadPoolExecutor(max_workers=8) as executor:
            reads = [executor.submit(read_many, index) for index in range(20)]
            writes = [executor.submit(write_one, index) for index in range(1, 6)]
            for future in writes:
                future.result()
            results = [future.result() for future in reads]

        self.assertTrue(all(total >= 10 for total, _ in results))
        self.assertEqual(registry.get_latest("invoice").version, "2.5.0")
        self.assertEqual(registry.stats().total_versions, 15)


if __name__ == "__main__":
    unittest.main()

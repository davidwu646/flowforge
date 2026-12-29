"""Tests for local plugin catalog indexing, search, serialization, and checksums."""

from __future__ import annotations

import hashlib
import json
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

from flowforge.plugins import (
    CatalogEntry,
    CatalogSearchResult,
    CatalogSortField,
    PluginCatalog,
    PluginCatalogConflictError,
    PluginCatalogError,
    PluginChecksumError,
    PluginConflictError,
    PluginError,
    PluginManifest,
    PluginManifestError,
    PluginNotFoundError,
    SHA256_HEX_PATTERN,
    verify_checksum,
)


SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64
T0 = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)


def make_manifest(
    name: str = "demo-plugin",
    version: str = "1.0.0",
    *,
    description: str = "Example plugin",
    capabilities: frozenset[str] | set[str] = frozenset(),
    api_version: str = "1.0",
    min_flowforge_version: str | None = "0.6.0",
) -> PluginManifest:
    module_name = f"test_{name.replace('-', '_')}"
    return PluginManifest(
        name=name,
        version=version,
        api_version=api_version,
        description=description,
        author="FlowForge Tests",
        entry_point=f"{module_name}:manifest",
        capabilities=capabilities,
        min_flowforge_version=min_flowforge_version,
    )


def make_entry(
    name: str = "demo-plugin",
    version: str = "1.0.0",
    *,
    source: str | None = None,
    sha256: str = SHA_A,
    size_bytes: int = 1024,
    published_at: datetime | str | None = None,
    tags: tuple[str, ...] | list[str] | None = None,
    description: str = "Example plugin",
    capabilities: frozenset[str] | set[str] = frozenset(),
    api_version: str = "1.0",
    min_flowforge_version: str | None = "0.6.0",
) -> CatalogEntry:
    manifest = make_manifest(
        name,
        version,
        description=description,
        capabilities=capabilities,
        api_version=api_version,
        min_flowforge_version=min_flowforge_version,
    )
    resolved_source = (
        f"https://plugins.example.test/{name}-{version}.whl"
        if source is None
        else source
    )
    return CatalogEntry(
        manifest=manifest,
        source=resolved_source,
        sha256=sha256,
        size_bytes=size_bytes,
        published_at=published_at,
        tags=tags,
    )


class CatalogEntryTests(unittest.TestCase):
    def test_entry_accepts_valid_metadata_and_normalizes_fields(self) -> None:
        entry = CatalogEntry(
            make_manifest(),
            "  https://plugins.example.test/demo.whl  ",
            "A" * 64,
            size=2048,
            published_at="2026-01-10T12:00:00Z",
            tags=[" Network ", "network", "HTTP", "", "http"],
        )

        self.assertEqual(entry.source, "https://plugins.example.test/demo.whl")
        self.assertEqual(entry.sha256, "a" * 64)
        self.assertEqual(entry.size_bytes, 2048)
        self.assertEqual(entry.size, 2048)
        self.assertEqual(entry.file_size, 2048)
        self.assertEqual(entry.checksum, "a" * 64)
        self.assertEqual(entry.tags, ("network", "http"))
        self.assertEqual(entry.published_at, T0)
        self.assertEqual(entry.name, "demo-plugin")
        self.assertEqual(entry.version, "1.0.0")
        self.assertIsInstance(entry, object)

    def test_entry_rejects_invalid_checksum_and_size(self) -> None:
        invalid_checksums = ["", "a" * 63, "g" * 64, "sha256:" + "a" * 64, 123]
        for sha256 in invalid_checksums:
            with self.subTest(sha256=sha256):
                with self.assertRaises(PluginCatalogError) as caught:
                    make_entry(sha256=sha256)  # type: ignore[arg-type]
                self.assertIsInstance(caught.exception, PluginError)
                self.assertEqual(caught.exception.field, "sha256")

        invalid_sizes = [-1, True, 1.5, "10"]
        for size in invalid_sizes:
            with self.subTest(size=size):
                with self.assertRaises(PluginCatalogError) as caught:
                    make_entry(size_bytes=size)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.field, "size_bytes")
                self.assertEqual(caught.exception.reason, "invalid_size")

        with self.assertRaises(PluginCatalogError):
            CatalogEntry(make_manifest(), "https://example.test/a", SHA_A)
        with self.assertRaises(PluginCatalogError):
            CatalogEntry(
                make_manifest(),
                "https://example.test/a",
                SHA_A,
                size_bytes=1,
                size=1,
            )

    def test_entry_rejects_invalid_manifest_source_tags_and_timestamp(self) -> None:
        with self.assertRaises(PluginCatalogError) as caught:
            CatalogEntry(
                "not-a-manifest",  # type: ignore[arg-type]
                "https://example.test/a",
                SHA_A,
                size_bytes=1,
            )
        self.assertEqual(caught.exception.field, "manifest")

        for source in ("", "   ", 42):
            with self.subTest(source=source):
                with self.assertRaises(PluginCatalogError) as caught:
                    make_entry(source=source)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.field, "source")

        for tags in ("network", {"network": True}, ["network", 1]):
            with self.subTest(tags=tags):
                with self.assertRaises(PluginCatalogError) as caught:
                    make_entry(tags=tags)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.field, "tags")

        with self.assertRaises(PluginCatalogError) as caught:
            make_entry(published_at="not-a-timestamp")
        self.assertEqual(caught.exception.field, "published_at")

    def test_entry_to_dict_from_dict_round_trip_is_json_compatible(self) -> None:
        entry = make_entry(
            "round-trip",
            "2.1.0-rc.1",
            published_at=datetime(
                2026,
                2,
                3,
                4,
                5,
                6,
                123456,
                tzinfo=timezone(timedelta(hours=8)),
            ),
            tags=["Tools", "tools", "HTTP"],
        )

        payload = entry.to_dict()
        rendered = json.dumps(payload)
        self.assertIn("2026-02-02T20:05:06.123456+00:00", rendered)
        self.assertEqual(payload["tags"], ["tools", "http"])
        self.assertEqual(CatalogEntry.from_dict(json.loads(rendered)), entry)

    def test_entry_from_dict_strictly_rejects_unknown_fields_and_bad_types(self) -> None:
        valid = make_entry().to_dict()
        cases: list[tuple[str, dict[str, Any], str]] = [
            ("unknown", {**valid, "download_url": "https://example.test"}, "download_url"),
            ("missing_source", {k: v for k, v in valid.items() if k != "source"}, "source"),
            ("missing_size", {k: v for k, v in valid.items() if k != "size_bytes"}, "size_bytes"),
            ("bad_size", {**valid, "size_bytes": "10"}, "size_bytes"),
            ("bad_sha", {**valid, "sha256": "xyz"}, "sha256"),
            ("bad_tags", {**valid, "tags": "network"}, "tags"),
            ("bad_tags_item", {**valid, "tags": ["network", 5]}, "tags"),
            ("bad_published", {**valid, "published_at": 123}, "published_at"),
            ("bad_manifest", {**valid, "manifest": []}, "manifest"),
            ("bad_source", {**valid, "source": 42}, "source"),
        ]
        for label, payload, field_name in cases:
            with self.subTest(label=label):
                with self.assertRaises(PluginCatalogError) as caught:
                    CatalogEntry.from_dict(payload)
                self.assertEqual(caught.exception.field, field_name)

        with self.assertRaises(PluginCatalogError):
            CatalogEntry.from_dict([])  # type: ignore[arg-type]
        with self.assertRaises(PluginCatalogError):
            CatalogEntry.from_dict({**valid, "size": 1, "file_size": 2})


class PluginCatalogCollectionTests(unittest.TestCase):
    def test_add_allows_multiple_versions_and_rejects_duplicate_pair(self) -> None:
        catalog = PluginCatalog()
        v1 = catalog.add(make_entry("demo", "1.0.0"))
        v2 = catalog.add(make_entry("demo", "1.2.0"))
        other = catalog.add(make_entry("other", "1.0.0"))

        self.assertIs(catalog.add(make_entry("demo", "2.0.0")), catalog.get("demo", "2.0.0"))
        with self.assertRaises(PluginCatalogConflictError) as caught:
            catalog.add(make_entry("demo", "1.0.0"))
        self.assertIsInstance(caught.exception, PluginConflictError)
        self.assertIsInstance(caught.exception, PluginError)
        self.assertEqual(caught.exception.name, "demo")
        self.assertEqual(caught.exception.version, "1.0.0")
        self.assertEqual(caught.exception.details["name"], "demo")
        self.assertEqual(len(catalog), 4)
        self.assertIn("demo", catalog)
        self.assertIn("other", catalog)
        self.assertNotIn("missing", catalog)
        self.assertEqual(other.name, "other")
        self.assertEqual(v2.version, "1.2.0")

    def test_get_selects_highest_semver_with_prerelease_below_release(self) -> None:
        catalog = PluginCatalog()
        for version in (
            "1.0.0-alpha",
            "1.0.0-alpha.1",
            "1.0.0-alpha.beta",
            "1.0.0-beta",
            "1.0.0-beta.2",
            "1.0.0-beta.11",
            "1.0.0-rc.1",
            "1.0.0",
            "0.9.9",
        ):
            catalog.add(make_entry("demo", version))

        self.assertEqual(catalog.get("demo").version, "1.0.0")
        self.assertEqual(catalog.get("demo", "1.0.0-rc.1").version, "1.0.0-rc.1")
        versions = [entry.version for entry in catalog.list_entries("demo")]
        self.assertEqual(
            versions,
            [
                "0.9.9",
                "1.0.0-alpha",
                "1.0.0-alpha.1",
                "1.0.0-alpha.beta",
                "1.0.0-beta",
                "1.0.0-beta.2",
                "1.0.0-beta.11",
                "1.0.0-rc.1",
                "1.0.0",
            ],
        )
        catalog.add(make_entry("demo", "1.0.0+build.9"))
        self.assertEqual(catalog.get("demo", "1.0.0+build.9").version, "1.0.0+build.9")
        with self.assertRaises(PluginNotFoundError):
            catalog.get("missing")
        with self.assertRaises(PluginNotFoundError):
            catalog.get("demo", "9.9.9")

    def test_remove_selected_versions_and_remove_all(self) -> None:
        catalog = PluginCatalog(
            [
                make_entry("demo", "1.0.0"),
                make_entry("demo", "2.0.0"),
                make_entry("other", "1.0.0"),
            ]
        )

        self.assertEqual(catalog.remove("demo").version, "2.0.0")
        self.assertEqual(catalog.get("demo").version, "1.0.0")
        self.assertEqual(catalog.remove("demo", "1.0.0").version, "1.0.0")
        self.assertNotIn("demo", catalog)
        self.assertEqual(catalog.list_entries("demo"), [])
        with self.assertRaises(PluginNotFoundError):
            catalog.remove("demo")
        with self.assertRaises(PluginNotFoundError):
            catalog.remove("other", "2.0.0")

        catalog.add(make_entry("other", "2.0.0"))
        removed = catalog.remove_all("other")
        self.assertEqual([entry.version for entry in removed], ["1.0.0", "2.0.0"])
        self.assertEqual(len(catalog), 0)
        with self.assertRaises(PluginNotFoundError):
            catalog.remove_all("other")

    def test_list_entries_is_deterministic_by_name_and_semver(self) -> None:
        catalog = PluginCatalog(
            [
                make_entry("zeta", "1.10.0"),
                make_entry("alpha", "1.0.0"),
                make_entry("zeta", "1.2.0"),
                make_entry("alpha", "1.0.0-rc.1"),
                make_entry("beta", "0.1.0"),
            ]
        )

        listed = catalog.list_entries()

        self.assertEqual(
            [(entry.name, entry.version) for entry in listed],
            [
                ("alpha", "1.0.0-rc.1"),
                ("alpha", "1.0.0"),
                ("beta", "0.1.0"),
                ("zeta", "1.2.0"),
                ("zeta", "1.10.0"),
            ],
        )
        self.assertEqual(
            [entry.version for entry in catalog.list_entries("zeta")],
            ["1.2.0", "1.10.0"],
        )
        with self.assertRaises(PluginNotFoundError):
            catalog.list_entries(123)  # type: ignore[arg-type]


class PluginCatalogSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = PluginCatalog(
            [
                make_entry(
                    "http-client",
                    "1.0.0",
                    description="Makes outbound HTTP requests",
                    capabilities={"network"},
                    tags=["http", "web"],
                    published_at=T0,
                ),
                make_entry(
                    "http-client",
                    "1.2.0",
                    description="Makes outbound HTTP requests",
                    capabilities={"network"},
                    tags=["http", "web"],
                    published_at=T0 + timedelta(days=2),
                ),
                make_entry(
                    "file-watcher",
                    "1.0.0",
                    description="Watches local files",
                    capabilities={"filesystem"},
                    tags=["io"],
                    published_at=T0 + timedelta(days=1),
                    min_flowforge_version="0.7.0",
                ),
                make_entry(
                    "scheduler-helper",
                    "0.5.0",
                    description="Helps with HTTP callbacks and scheduling",
                    capabilities={"scheduler", "network"},
                    tags=["automation"],
                    published_at=None,
                    min_flowforge_version="0.6.0",
                ),
                make_entry(
                    "legacy-plugin",
                    "1.0.0",
                    description="Requires an older API",
                    capabilities={"network"},
                    api_version="0.9",
                    min_flowforge_version="0.6.0",
                ),
            ]
        )

    def test_search_matches_name_description_and_tags_case_insensitively(self) -> None:
        by_name = self.catalog.search("HTTP-CLIENT")
        self.assertEqual(
            [(entry.name, entry.version) for entry in by_name],
            [("http-client", "1.0.0"), ("http-client", "1.2.0")],
        )

        by_description = self.catalog.search("outbound")
        self.assertEqual(by_description.total, 2)

        by_tag = self.catalog.search("WEB")
        self.assertEqual(
            [(entry.name, entry.version) for entry in by_tag],
            [("http-client", "1.0.0"), ("http-client", "1.2.0")],
        )

        self.assertEqual(self.catalog.search("no-such-text").total, 0)
        self.assertEqual(self.catalog.search("   ").total, 5)

    def test_search_filters_capability_and_compatibility(self) -> None:
        network = self.catalog.search(capability="network")
        self.assertEqual(network.total, 4)

        filesystem = self.catalog.search(capability="filesystem")
        self.assertEqual([(entry.name, entry.version) for entry in filesystem], [("file-watcher", "1.0.0")])

        compatible_06 = self.catalog.search(only_compatible_with="0.6.0")
        self.assertEqual(
            [(entry.name, entry.version) for entry in compatible_06],
            [
                ("http-client", "1.0.0"),
                ("http-client", "1.2.0"),
                ("scheduler-helper", "0.5.0"),
            ],
        )

        compatible_07 = self.catalog.search(
            only_compatible_with="0.7.0",
            capability="filesystem",
        )
        self.assertEqual(
            [(entry.name, entry.version) for entry in compatible_07],
            [("file-watcher", "1.0.0")],
        )

        self.assertEqual(
            self.catalog.search(query="http", only_compatible_with="0.6.0").total,
            3,
        )

    def test_search_sorts_by_name_version_and_published_at_both_directions(self) -> None:
        by_name = self.catalog.search(sort_by="name")
        self.assertEqual(
            [entry.name for entry in by_name],
            [
                "file-watcher",
                "http-client",
                "http-client",
                "legacy-plugin",
                "scheduler-helper",
            ],
        )
        self.assertEqual(
            [entry.name for entry in self.catalog.search(sort_by="name", ascending=False)],
            [
                "scheduler-helper",
                "legacy-plugin",
                "http-client",
                "http-client",
                "file-watcher",
            ],
        )

        by_version = self.catalog.search(sort_by="version")
        self.assertEqual(
            [(entry.name, entry.version) for entry in by_version],
            [
                ("scheduler-helper", "0.5.0"),
                ("file-watcher", "1.0.0"),
                ("http-client", "1.0.0"),
                ("legacy-plugin", "1.0.0"),
                ("http-client", "1.2.0"),
            ],
        )
        self.assertEqual(by_version[0].version, "0.5.0")
        descending_versions = self.catalog.search(sort_by="version", descending=True)
        self.assertEqual(descending_versions[0].version, "1.2.0")

        by_published = self.catalog.search(sort_by="published_at")
        self.assertEqual(
            [(entry.name, entry.version) for entry in by_published],
            [
                ("http-client", "1.0.0"),
                ("file-watcher", "1.0.0"),
                ("http-client", "1.2.0"),
                ("legacy-plugin", "1.0.0"),
                ("scheduler-helper", "0.5.0"),
            ],
        )
        self.assertEqual(by_published[-1].name, "scheduler-helper")
        published_desc = self.catalog.search(sort_by="published_at", reverse=True)
        self.assertEqual(published_desc[0].version, "1.2.0")
        self.assertEqual(published_desc[-1].name, "scheduler-helper")

        with self.assertRaises(PluginCatalogError) as caught:
            self.catalog.search(sort_by="downloads")
        self.assertEqual(caught.exception.field, "sort_by")

    def test_search_pagination_returns_total_page_metadata_and_aliases(self) -> None:
        page = self.catalog.search(sort_by=CatalogSortField.NAME, limit=2, offset=1)

        self.assertIsInstance(page, CatalogSearchResult)
        self.assertEqual(
            [(entry.name, entry.version) for entry in page],
            [("http-client", "1.0.0"), ("http-client", "1.2.0")],
        )
        self.assertEqual(page.items, page.entries)
        self.assertEqual(page.items, page.results)
        self.assertEqual(page.total, 5)
        self.assertEqual(page.limit, 2)
        self.assertEqual(page.offset, 1)
        self.assertTrue(page.has_more)
        self.assertEqual(len(page), 2)
        self.assertEqual(page[0].name, "http-client")
        self.assertEqual(page[:1][0].name, "http-client")
        serialized = page.to_dict()
        self.assertEqual(serialized["total"], 5)
        self.assertEqual(len(serialized["items"]), 2)
        json.dumps(serialized)

        last = self.catalog.search(limit=2, offset=4)
        self.assertFalse(last.has_more)
        beyond = self.catalog.search(limit=2, offset=99)
        self.assertEqual(beyond.items, ())
        self.assertEqual(beyond.total, 5)

        for bad_limit in (0, -1, True, "2"):
            with self.subTest(limit=bad_limit):
                with self.assertRaises(PluginCatalogError) as caught:
                    self.catalog.search(limit=bad_limit)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.field, "limit")
        for bad_offset in (-1, True, "1"):
            with self.subTest(offset=bad_offset):
                with self.assertRaises(PluginCatalogError) as caught:
                    self.catalog.search(offset=bad_offset)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.field, "offset")

    def test_search_validates_optional_filter_arguments(self) -> None:
        invalid_cases: list[tuple[str, dict[str, Any], str]] = [
            ("query_type", {"query": 42}, "query"),
            ("capability_empty", {"capability": "  "}, "capability"),
            ("capability_type", {"capability": 1}, "capability"),
            ("compat_type", {"only_compatible_with": 1}, "only_compatible_with"),
            ("compat_semver", {"only_compatible_with": "0.6"}, "only_compatible_with"),
            ("ascending_type", {"ascending": 1}, "ascending"),
            ("descending_type", {"descending": "yes"}, "descending"),
            ("reverse_type", {"reverse": 0}, "reverse"),
        ]
        for label, kwargs, field_name in invalid_cases:
            with self.subTest(label=label):
                with self.assertRaises((PluginCatalogError, PluginManifestError)) as caught:
                    self.catalog.search(**kwargs)
                self.assertEqual(caught.exception.details["field"], field_name)


class PluginCatalogSerializationAndChecksumTests(unittest.TestCase):
    def test_catalog_to_dict_from_dict_round_trip_is_stable(self) -> None:
        catalog = PluginCatalog(
            [
                make_entry("zeta", "1.0.0", sha256=SHA_A, tags=["Zed"]),
                make_entry("alpha", "2.0.0", sha256=SHA_B, published_at=T0),
                make_entry("alpha", "1.0.0", sha256=SHA_C),
            ]
        )

        payload = catalog.to_dict()
        json.dumps(payload)
        restored = PluginCatalog.from_dict(json.loads(json.dumps(payload)))

        self.assertEqual(restored, catalog)
        self.assertEqual(restored.to_dict(), payload)
        self.assertEqual(
            [(entry.name, entry.version) for entry in restored.list_entries()],
            [("alpha", "1.0.0"), ("alpha", "2.0.0"), ("zeta", "1.0.0")],
        )

    def test_catalog_from_dict_rejects_unknown_fields_wrong_types_and_duplicates(self) -> None:
        valid_entry = make_entry().to_dict()
        invalid_cases: list[tuple[str, Any, str]] = [
            ("not_mapping", [], "catalog"),
            ("unknown_catalog_field", {"entries": [], "version": 1}, "version"),
            ("missing_entries", {}, "entries"),
            ("entries_not_list", {"entries": {}}, "entries"),
            ("entry_not_mapping", {"entries": ["bad"]}, "entries"),
            (
                "entry_unknown_field",
                {"entries": [{**valid_entry, "extra": True}]},
                "extra",
            ),
            (
                "entry_bad_manifest",
                {"entries": [{**valid_entry, "manifest": {}}]},
                "name",
            ),
            ("entry_bad_sha", {"entries": [{**valid_entry, "sha256": "short"}]}, "sha256"),
            (
                "duplicate_pair",
                {"entries": [valid_entry, dict(valid_entry)]},
                "sha256",
            ),
        ]
        for label, payload, expected_field in invalid_cases:
            with self.subTest(label=label):
                with self.assertRaises((PluginError, PluginManifestError)) as caught:
                    PluginCatalog.from_dict(payload)
                if label == "duplicate_pair":
                    self.assertIsInstance(caught.exception, PluginCatalogConflictError)
                    self.assertEqual(caught.exception.version, "1.0.0")
                else:
                    self.assertEqual(caught.exception.details["field"], expected_field)

    def test_verify_checksum_accepts_matching_bytes_and_rejects_mismatch_safely(self) -> None:
        data = b"secret plugin archive bytes"
        secret_digest = hashlib.sha256(data).hexdigest()
        entry = make_entry(sha256=secret_digest, size_bytes=len(data))

        self.assertTrue(verify_checksum(entry, data))
        self.assertTrue(entry.verify_checksum(bytearray(data)))
        self.assertTrue(entry.verify_checksum(memoryview(data)))

        catalog = PluginCatalog([entry])
        wrong_data = b"credential-material-that-must-not-leak"
        with self.assertRaises(PluginChecksumError) as caught:
            catalog.verify_checksum(entry, wrong_data)
        error = caught.exception
        self.assertIsInstance(error, PluginError)
        self.assertIsInstance(error, PluginCatalogError)
        self.assertEqual(error.code, "PLUGIN_CHECKSUM_ERROR")
        self.assertEqual(error.name, entry.name)
        self.assertEqual(error.version, entry.version)
        self.assertEqual(error.expected_sha256, secret_digest)
        self.assertNotIn("credential-material", str(error))
        self.assertNotIn("credential-material", repr(error))
        self.assertNotIn("credential-material", repr(dict(error.details)))
        self.assertNotIn(
            hashlib.sha256(wrong_data).hexdigest(),
            repr(dict(error.details)),
        )

    def test_verify_checksum_validates_argument_types(self) -> None:
        entry = make_entry(sha256=hashlib.sha256(b"x").hexdigest())

        with self.assertRaises(PluginCatalogError) as caught:
            verify_checksum("not-an-entry", b"x")  # type: ignore[arg-type]
        self.assertEqual(caught.exception.field, "entry")

        with self.assertRaises(PluginCatalogError) as caught:
            verify_checksum(entry, "not-bytes")  # type: ignore[arg-type]
        self.assertEqual(caught.exception.field, "data")

    def test_public_exports_and_sha256_pattern(self) -> None:
        import flowforge.plugins as plugins

        for symbol in (
            "CatalogEntry",
            "CatalogSearchResult",
            "CatalogSortField",
            "PluginCatalog",
            "PluginCatalogConflictError",
            "PluginCatalogError",
            "PluginChecksumError",
            "PluginChecksumMismatchError",
            "SHA256_HEX_PATTERN",
            "verify_checksum",
        ):
            with self.subTest(symbol=symbol):
                self.assertTrue(hasattr(plugins, symbol))
                self.assertIn(symbol, plugins.__all__)
        self.assertIsNotNone(SHA256_HEX_PATTERN.fullmatch("0123456789abcdef" * 4))
        self.assertIsNone(SHA256_HEX_PATTERN.fullmatch("z" * 64))


if __name__ == "__main__":
    unittest.main()

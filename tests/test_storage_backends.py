"""Behavior parity and implementation-specific tests for storage backends."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from flowforge.storage.backends import (
    DEFAULT_CONTENT_TYPE,
    InMemoryBackend,
    LocalDiskBackend,
    StorageBackend,
    backend_usage,
)
from flowforge.storage.errors import (
    InvalidStorageKeyError,
    StorageObjectNotFoundError,
    StorageSerializationError,
    StorageValidationError,
)
from flowforge.storage.models import (
    ObjectMetadata,
    StorageClass,
    StorageKey,
    sha256_hex,
)

T0 = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


class BackendBehaviorMixin:
    """Shared behavior suite exercised against every backend implementation."""

    backend: StorageBackend

    def key(self, path: str, tenant: str = "acme") -> StorageKey:
        return StorageKey.parse(f"tenants/{tenant}/{path}")

    def test_behavior_backend_satisfies_protocol(self) -> None:
        self.assertIsInstance(self.backend, StorageBackend)

    def test_behavior_put_get_roundtrip(self) -> None:
        key = self.key("reports/a.txt")
        metadata = self.backend.put(key, b"hello", now=T0)
        self.assertIsInstance(metadata, ObjectMetadata)
        self.assertEqual(self.backend.get(key), b"hello")
        self.assertEqual(metadata.etag, sha256_hex(b"hello"))
        self.assertEqual(metadata.size, 5)

    def test_behavior_put_default_content_type(self) -> None:
        key = self.key("blob.bin")
        metadata = self.backend.put(key, b"\x00\x01", now=T0)
        self.assertEqual(metadata.content_type, DEFAULT_CONTENT_TYPE)

    def test_behavior_put_custom_content_type(self) -> None:
        key = self.key("report.csv")
        metadata = self.backend.put(
            key, b"a,b\n1,2\n", content_type="text/csv", now=T0
        )
        self.assertEqual(metadata.content_type, "text/csv")
        self.assertEqual(self.backend.head(key).content_type, "text/csv")

    def test_behavior_put_empty_payload(self) -> None:
        key = self.key("empty.bin")
        metadata = self.backend.put(key, b"", now=T0)
        self.assertEqual(metadata.size, 0)
        self.assertEqual(metadata.etag, sha256_hex(b""))
        self.assertEqual(self.backend.get(key), b"")

    def test_behavior_put_binary_payload(self) -> None:
        payload = bytes(range(256)) * 4
        key = self.key("dir/binary.dat")
        self.backend.put(key, payload, now=T0)
        self.assertEqual(self.backend.get(key), payload)

    def test_behavior_put_accepts_bytearray_and_isolates(self) -> None:
        source = bytearray(b"original")
        key = self.key("mutable.bin")
        self.backend.put(key, source, now=T0)
        source[:] = b"mutated!"
        self.assertEqual(self.backend.get(key), b"original")

    def test_behavior_put_returns_fresh_metadata_instances(self) -> None:
        key = self.key("meta.bin")
        self.backend.put(key, b"x", now=T0)
        first = self.backend.head(key)
        second = self.backend.head(key)
        self.assertEqual(first, second)
        self.assertIsNot(first, second)

    def test_behavior_overwrite_updates_metadata(self) -> None:
        key = self.key("overwrite.txt")
        self.backend.put(key, b"first", content_type="text/plain", now=T0)
        later = T0 + timedelta(minutes=5)
        updated = self.backend.put(
            key, b"second-longer", content_type="text/plain", now=later
        )
        self.assertEqual(updated.size, 13)
        self.assertEqual(updated.etag, sha256_hex(b"second-longer"))
        self.assertEqual(updated.created_at, T0)
        self.assertEqual(updated.updated_at, later)
        self.assertEqual(self.backend.get(key), b"second-longer")

    def test_behavior_put_custom_metadata_roundtrip(self) -> None:
        key = self.key("meta/custom.bin")
        metadata = self.backend.put(
            key, b"data", custom_metadata={"owner": "alice", "trace": "t-1"}, now=T0
        )
        self.assertEqual(dict(metadata.custom_metadata), {"owner": "alice", "trace": "t-1"})
        self.assertEqual(
            dict(self.backend.head(key).custom_metadata),
            {"owner": "alice", "trace": "t-1"},
        )

    def test_behavior_put_storage_class_roundtrip(self) -> None:
        key = self.key("archive/old.bin")
        self.backend.put(key, b"old", storage_class=StorageClass.ARCHIVE, now=T0)
        self.assertEqual(self.backend.head(key).storage_class, StorageClass.ARCHIVE)

    def test_behavior_put_custom_metadata_is_isolated(self) -> None:
        source = {"owner": "alice"}
        key = self.key("meta/isolated.bin")
        metadata = self.backend.put(key, b"data", custom_metadata=source, now=T0)
        source["owner"] = "mallory"
        self.assertEqual(dict(metadata.custom_metadata), {"owner": "alice"})
        self.assertEqual(dict(self.backend.head(key).custom_metadata), {"owner": "alice"})

    def test_behavior_put_now_controls_created_at(self) -> None:
        key = self.key("timestamped.bin")
        metadata = self.backend.put(key, b"x", now=T0)
        self.assertEqual(metadata.created_at, T0)
        self.assertEqual(metadata.updated_at, T0)

    def test_behavior_put_rejects_invalid_arguments(self) -> None:
        key = self.key("invalid.bin")
        with self.assertRaises(StorageValidationError):
            self.backend.put("tenants/acme/x", b"x")  # type: ignore[arg-type]
        with self.assertRaises(StorageValidationError):
            self.backend.put(key, "not-bytes")  # type: ignore[arg-type]
        with self.assertRaises(StorageValidationError):
            self.backend.put(key, b"x", content_type="bad")
        with self.assertRaises(StorageValidationError):
            self.backend.put(key, b"x", storage_class="COLD")  # type: ignore[arg-type]
        with self.assertRaises(StorageValidationError):
            self.backend.put(key, b"x", now="2027-01-01")  # type: ignore[arg-type]

    def test_behavior_get_missing_raises_not_found(self) -> None:
        with self.assertRaises(StorageObjectNotFoundError) as ctx:
            self.backend.get(self.key("missing.bin"))
        self.assertIn("tenants/acme/missing.bin", ctx.exception.key)

    def test_behavior_head_missing_raises_not_found(self) -> None:
        with self.assertRaises(StorageObjectNotFoundError):
            self.backend.head(self.key("missing.bin"))

    def test_behavior_exists(self) -> None:
        key = self.key("exists.bin")
        self.assertFalse(self.backend.exists(key))
        self.backend.put(key, b"x", now=T0)
        self.assertTrue(self.backend.exists(key))
        self.backend.delete(key)
        self.assertFalse(self.backend.exists(key))

    def test_behavior_delete_existing_returns_true(self) -> None:
        key = self.key("delete-me.bin")
        self.backend.put(key, b"payload", now=T0)
        self.assertTrue(self.backend.delete(key))
        self.assertFalse(self.backend.exists(key))
        with self.assertRaises(StorageObjectNotFoundError):
            self.backend.get(key)
        with self.assertRaises(StorageObjectNotFoundError):
            self.backend.head(key)

    def test_behavior_delete_missing_returns_false(self) -> None:
        self.assertFalse(self.backend.delete(self.key("never-existed")))
        self.assertFalse(self.backend.delete(self.key("never-existed")))

    def test_behavior_get_head_delete_validate_key_object(self) -> None:
        for method in (self.backend.get, self.backend.head, self.backend.delete, self.backend.exists):
            with self.subTest(method=method.__name__):
                with self.assertRaises(StorageValidationError):
                    method("tenants/acme/x")  # type: ignore[arg-type]

    def test_behavior_list_empty_backend(self) -> None:
        self.assertEqual(self.backend.list(), [])
        self.assertEqual(self.backend.list(tenant="acme"), [])

    def test_behavior_list_returns_sorted_keys(self) -> None:
        for path in ("z.txt", "a/b.txt", "a/a.txt", "m.txt"):
            self.backend.put(self.key(path), path.encode(), now=T0)
        listed = self.backend.list(tenant="acme")
        self.assertEqual(
            [item.key.key for item in listed],
            [
                "tenants/acme/a/a.txt",
                "tenants/acme/a/b.txt",
                "tenants/acme/m.txt",
                "tenants/acme/z.txt",
            ],
        )

    def test_behavior_list_returns_metadata(self) -> None:
        key = self.key("meta/list.txt")
        self.backend.put(key, b"abc", content_type="text/plain", now=T0)
        [listed] = self.backend.list(tenant="acme")
        self.assertEqual(listed.key, key)
        self.assertEqual(listed.size, 3)
        self.assertEqual(listed.etag, sha256_hex(b"abc"))
        self.assertEqual(listed.content_type, "text/plain")

    def test_behavior_list_filters_by_tenant(self) -> None:
        self.backend.put(self.key("a.txt", tenant="acme"), b"a", now=T0)
        self.backend.put(self.key("a.txt", tenant="globex"), b"g", now=T0)
        self.assertEqual(
            [item.key.key for item in self.backend.list(tenant="acme")],
            ["tenants/acme/a.txt"],
        )
        self.assertEqual(
            [item.key.key for item in self.backend.list(tenant="globex")],
            ["tenants/globex/a.txt"],
        )
        self.assertEqual(len(self.backend.list()), 2)

    def test_behavior_list_filters_by_prefix(self) -> None:
        self.backend.put(self.key("reports/2026/a.csv"), b"1", now=T0)
        self.backend.put(self.key("reports/2027/b.csv"), b"2", now=T0)
        self.backend.put(self.key("reports-old/c.csv"), b"3", now=T0)
        listed = self.backend.list(tenant="acme", prefix="tenants/acme/reports/2027/")
        self.assertEqual([item.key.key for item in listed], ["tenants/acme/reports/2027/b.csv"])

    def test_behavior_list_prefix_matches_full_key(self) -> None:
        self.backend.put(self.key("reports/a.csv"), b"1", now=T0)
        listed = self.backend.list(prefix="tenants/acme/reports/")
        self.assertEqual(len(listed), 1)
        self.assertEqual(self.backend.list(prefix="tenants/globex/"), [])

    def test_behavior_list_after_delete(self) -> None:
        first = self.key("a.txt")
        second = self.key("b.txt")
        self.backend.put(first, b"a", now=T0)
        self.backend.put(second, b"b", now=T0)
        self.backend.delete(first)
        self.assertEqual([item.key for item in self.backend.list(tenant="acme")], [second])

    def test_behavior_list_rejects_non_string_prefix(self) -> None:
        with self.assertRaises(StorageValidationError):
            self.backend.list(prefix=1)  # type: ignore[arg-type]

    def test_behavior_multiple_tenants_and_nested_paths(self) -> None:
        paths = [
            ("acme", "a/b/c/file-1.txt"),
            ("acme", "a/b/file-2.txt"),
            ("globex", "x/y/file-3.txt"),
        ]
        for tenant, path in paths:
            self.backend.put(self.key(path, tenant=tenant), path.encode(), now=T0)
        self.assertEqual(len(self.backend.list(tenant="acme")), 2)
        self.assertEqual(len(self.backend.list(tenant="globex")), 1)
        self.assertEqual(len(self.backend.list()), 3)


class InMemoryBackendTests(BackendBehaviorMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.backend = InMemoryBackend()

    def test_memory_get_returns_independent_copy(self) -> None:
        key = self.key("isolation.bin")
        self.backend.put(key, b"payload", now=T0)
        first = self.backend.get(key)
        self.assertEqual(first, b"payload")
        # bytes are immutable; overwriting the store must not alter prior reads
        self.backend.put(key, b"changed", now=T0)
        self.assertEqual(first, b"payload")
        self.assertEqual(self.backend.get(key), b"changed")

    def test_memory_object_count_and_clear(self) -> None:
        self.assertEqual(self.backend.object_count(), 0)
        self.backend.put(self.key("a"), b"1", now=T0)
        self.backend.put(self.key("b"), b"2", now=T0)
        self.assertEqual(self.backend.object_count(), 2)
        self.backend.clear()
        self.assertEqual(self.backend.object_count(), 0)
        self.assertEqual(self.backend.list(), [])

    def test_memory_thread_safe_concurrent_puts(self) -> None:
        errors: list[BaseException] = []

        def worker(index: int) -> None:
            try:
                for attempt in range(10):
                    key = self.key(f"thread-{index}/item-{attempt}.bin")
                    self.backend.put(key, f"{index}-{attempt}".encode(), now=T0)
                    self.assertEqual(
                        self.backend.get(key), f"{index}-{attempt}".encode()
                    )
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.backend.list(tenant="acme")), 80)

    def test_memory_backend_usage(self) -> None:
        self.backend.put(self.key("a"), b"1234", now=T0)
        self.backend.put(self.key("b"), b"12", now=T0)
        self.assertEqual(backend_usage(self.backend, tenant="acme"), (2, 6))
        self.assertEqual(backend_usage(self.backend, tenant="globex"), (0, 0))


class LocalDiskBackendTests(BackendBehaviorMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "store"
        self.backend = LocalDiskBackend(self.root)

    def test_disk_creates_root_directory(self) -> None:
        self.assertTrue(self.root.is_dir())
        self.assertEqual(self.backend.root, self.root.resolve())

    def test_disk_rejects_file_root(self) -> None:
        file_path = Path(self._tmp.name) / "not-a-dir"
        file_path.write_text("x", encoding="utf-8")
        with self.assertRaises(StorageValidationError):
            LocalDiskBackend(file_path)
        with self.assertRaises(StorageValidationError):
            LocalDiskBackend(123)  # type: ignore[arg-type]

    def test_disk_writes_expected_layout(self) -> None:
        key = self.key("reports/2027/q1.csv")
        self.backend.put(key, b"a,b\n", now=T0)
        object_path = self.root / "tenants" / "acme" / "reports" / "2027" / "q1.csv"
        self.assertTrue(object_path.is_file())
        self.assertEqual(object_path.read_bytes(), b"a,b\n")
        self.assertTrue((self.root / ".flowforge-meta" / key.key).is_file())

    def test_disk_atomic_write_leaves_no_temp_files(self) -> None:
        key = self.key("nested/atomic.bin")
        self.backend.put(key, b"payload", now=T0)
        parent = (self.root / "tenants" / "acme" / "nested").resolve()
        leftovers = [p.name for p in parent.iterdir() if p.name.startswith(".ff-tmp-")]
        self.assertEqual(leftovers, [])

    def test_disk_replace_failure_preserves_previous_object(self) -> None:
        key = self.key("atomic-fail.bin")
        self.backend.put(key, b"original", now=T0)
        with mock.patch(
            "flowforge.storage.backends.os.replace",
            side_effect=OSError("simulated crash"),
        ):
            with self.assertRaises(OSError):
                self.backend.put(key, b"replacement", now=T0)
        self.assertEqual(self.backend.get(key), b"original")
        parent = (self.root / "tenants" / "acme").resolve()
        leftovers = [p.name for p in parent.iterdir() if p.name.startswith(".ff-tmp-")]
        self.assertEqual(leftovers, [])

    def test_disk_fsync_option(self) -> None:
        fsync_backend = LocalDiskBackend(self.root, fsync=True)
        self.assertTrue(fsync_backend.fsync)
        self.assertFalse(self.backend.fsync)
        key = self.key("fsync.bin")
        with mock.patch(
            "flowforge.storage.backends.os.fsync", wraps=os.fsync
        ) as fsync_mock:
            fsync_backend.put(key, b"durable", now=T0)
        self.assertGreaterEqual(fsync_mock.call_count, 1)
        self.assertEqual(self.backend.get(key), b"durable")

    def test_disk_resolve_path_stays_under_root(self) -> None:
        path = self.backend.resolve_path("tenants/acme/a/b.txt")
        self.assertTrue(path.is_relative_to(self.root.resolve()))
        with self.assertRaises(InvalidStorageKeyError):
            self.backend.resolve_path("tenants/acme/../../etc/passwd")
        with self.assertRaises(InvalidStorageKeyError):
            self.backend.resolve_path("/tenants/acme/a")
        with self.assertRaises(InvalidStorageKeyError):
            self.backend.resolve_path("tenants/acme/a\\b")

    def test_disk_rejects_symbolic_link_escape(self) -> None:
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        (self.root / "tenants").mkdir(parents=True, exist_ok=True)
        link = self.root / "tenants" / "acme"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):  # pragma: no cover
            self.skipTest("symlinks unavailable")
        key = self.key("escaped.txt")
        with self.assertRaises(InvalidStorageKeyError):
            self.backend.put(key, b"escape", now=T0)
        self.assertFalse((outside / "escaped.txt").exists())

    def test_disk_rejects_reserved_metadata_location(self) -> None:
        with self.assertRaises(InvalidStorageKeyError):
            self.backend.resolve_path("tenants/.flowforge-meta/anything")
        # a tenant literally named ".flowforge-meta" is invalid at key level
        with self.assertRaises(InvalidStorageKeyError):
            StorageKey.parse("tenants/.flowforge-meta/file")

    def test_disk_direct_file_head_fallback_without_metadata(self) -> None:
        manual = self.root / "tenants" / "acme" / "manual.bin"
        manual.parent.mkdir(parents=True, exist_ok=True)
        manual.write_bytes(b"manual-bytes")
        key = self.key("manual.bin")
        metadata = self.backend.head(key)
        self.assertEqual(metadata.size, len(b"manual-bytes"))
        self.assertEqual(metadata.etag, sha256_hex(b"manual-bytes"))
        self.assertEqual(metadata.content_type, DEFAULT_CONTENT_TYPE)
        self.assertEqual(self.backend.get(key), b"manual-bytes")
        listed = self.backend.list(tenant="acme")
        self.assertEqual([item.key for item in listed], [key])

    def test_disk_corrupt_metadata_raises_serialization_error(self) -> None:
        key = self.key("corrupt.bin")
        self.backend.put(key, b"payload", now=T0)
        meta_path = self.root / ".flowforge-meta" / key.key
        meta_path.write_text("{not-json", encoding="utf-8")
        with self.assertRaises(StorageSerializationError):
            self.backend.head(key)
        # overwrite recovers from corrupt metadata
        recovered = self.backend.put(key, b"fresh", now=T0)
        self.assertEqual(recovered.size, 5)
        self.assertEqual(self.backend.head(key).size, 5)

    def test_disk_list_ignores_temp_and_invalid_files(self) -> None:
        self.backend.put(self.key("valid.txt"), b"ok", now=T0)
        tenant_dir = self.root / "tenants" / "acme"
        (tenant_dir / ".ff-tmp-leftover").write_bytes(b"partial")
        invalid_dir = self.root / "tenants" / "INVALID TENANT"
        invalid_dir.mkdir(parents=True, exist_ok=True)
        (invalid_dir / "junk.bin").write_bytes(b"junk")
        listed = self.backend.list()
        self.assertEqual([item.key.key for item in listed], ["tenants/acme/valid.txt"])

    def test_disk_delete_prunes_empty_directories(self) -> None:
        key = self.key("deep/nested/dir/file.txt")
        self.backend.put(key, b"x", now=T0)
        deep_dir = self.root / "tenants" / "acme" / "deep"
        self.assertTrue(deep_dir.is_dir())
        self.backend.delete(key)
        self.assertFalse(deep_dir.exists())
        self.assertFalse((self.root / "tenants" / "acme").exists())
        self.assertTrue((self.root / "tenants").is_dir())

    def test_disk_persists_across_backend_instances(self) -> None:
        key = self.key("persist/data.txt")
        self.backend.put(
            key,
            b"persisted",
            content_type="text/plain",
            custom_metadata={"owner": "alice"},
            storage_class=StorageClass.ARCHIVE,
            now=T0,
        )
        reopened = LocalDiskBackend(self.root)
        metadata = reopened.head(key)
        self.assertEqual(metadata.size, 9)
        self.assertEqual(metadata.content_type, "text/plain")
        self.assertEqual(dict(metadata.custom_metadata), {"owner": "alice"})
        self.assertEqual(metadata.storage_class, StorageClass.ARCHIVE)
        self.assertEqual(metadata.created_at, T0)
        self.assertEqual(metadata.etag, sha256_hex(b"persisted"))
        self.assertEqual(reopened.get(key), b"persisted")

    def test_disk_atomic_write_cleans_temp_when_write_fails(self) -> None:
        key = self.key("write-fail.bin")

        def failing_replace(src: str, dst: str) -> None:
            raise OSError("cannot replace")

        with mock.patch(
            "flowforge.storage.backends.os.replace", side_effect=failing_replace
        ):
            with self.assertRaises(OSError):
                self.backend.put(key, b"data", now=T0)
        self.assertFalse(self.backend.exists(key))
        tenants_dir = self.root / "tenants" / "acme"
        leftovers = (
            [p.name for p in tenants_dir.iterdir() if p.name.startswith(".ff-tmp-")]
            if tenants_dir.exists()
            else []
        )
        self.assertEqual(leftovers, [])

    def test_disk_backend_usage(self) -> None:
        self.backend.put(self.key("a"), b"123", now=T0)
        self.backend.put(self.key("b"), b"45678", now=T0)
        self.assertEqual(backend_usage(self.backend, tenant="acme"), (2, 8))


if __name__ == "__main__":
    unittest.main()

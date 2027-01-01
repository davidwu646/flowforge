"""Tests for the tenant-scoped storage service."""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from flowforge.storage.backends import InMemoryBackend, LocalDiskBackend
from flowforge.storage.errors import (
    ChecksumMismatchError,
    CrossTenantOperationError,
    InvalidContinuationTokenError,
    InvalidStorageKeyError,
    PresignError,
    QuotaExceededError,
    StorageObjectNotFoundError,
    StorageSerializationError,
    StorageValidationError,
)
from flowforge.storage.models import (
    INTERNAL_PATH_PREFIX,
    ObjectMetadata,
    StorageClass,
    StorageKey,
    sha256_hex,
)
from flowforge.storage.service import (
    STATE_FORMAT,
    STATE_VERSION,
    LifecycleAction,
    LifecycleRule,
    ListPage,
    StorageService,
    TenantQuota,
)

T0 = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


class MutableClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> None:
        self.value = self.value + timedelta(**kwargs)


class ServiceTestBase(unittest.TestCase):
    def make_backend(self):
        return InMemoryBackend()

    def setUp(self) -> None:
        self.backend = self.make_backend()
        self.clock = MutableClock(T0)
        self.service = StorageService(
            self.backend,
            clock=self.clock,
            presign_secret="super-secret-key",
            presign_base_url="https://files.example.test",
        )


class BasicOperationTests(ServiceTestBase):
    def test_put_and_get(self) -> None:
        metadata = self.service.put("acme", "reports/a.txt", b"hello")
        self.assertEqual(metadata.size, 5)
        self.assertEqual(metadata.key.key, "tenants/acme/reports/a.txt")
        self.assertEqual(self.service.get("acme", "reports/a.txt"), b"hello")

    def test_put_and_get_with_full_key(self) -> None:
        self.service.put("acme", "tenants/acme/a.txt", b"hello")
        self.assertEqual(self.service.get("acme", "tenants/acme/a.txt"), b"hello")
        metadata = self.service.head("acme", "a.txt")
        self.assertEqual(metadata.size, 5)

    def test_put_accepts_storage_key_object(self) -> None:
        key = StorageKey.parse("tenants/acme/obj.bin")
        self.service.put("acme", key, b"data")
        self.assertEqual(self.service.get("acme", key), b"data")
        self.assertTrue(self.service.exists("acme", key))

    def test_put_tenant_mismatch_rejected(self) -> None:
        with self.assertRaises(CrossTenantOperationError) as ctx:
            self.service.put("acme", "tenants/globex/a.txt", b"x")
        self.assertEqual(ctx.exception.source_tenant, "acme")
        self.assertEqual(ctx.exception.destination_tenant, "globex")
        self.assertFalse(self.service.exists("globex", "a.txt"))

    def test_invalid_tenant_rejected(self) -> None:
        for tenant in ("", "bad tenant", "../x", 5):
            with self.subTest(tenant=tenant):
                with self.assertRaises((StorageValidationError, InvalidStorageKeyError)):
                    self.service.put(tenant, "a.txt", b"x")  # type: ignore[arg-type]

    def test_invalid_key_rejected(self) -> None:
        for key in ("../escape", "/abs", "a//b", "a\\b", "bad\x00"):
            with self.subTest(key=key):
                with self.assertRaises(InvalidStorageKeyError):
                    self.service.put("acme", key, b"x")

    def test_put_rejects_non_bytes(self) -> None:
        with self.assertRaises(StorageValidationError):
            self.service.put("acme", "a.txt", "text")  # type: ignore[arg-type]

    def test_get_missing_raises(self) -> None:
        with self.assertRaises(StorageObjectNotFoundError):
            self.service.get("acme", "missing.txt")

    def test_head_missing_raises(self) -> None:
        with self.assertRaises(StorageObjectNotFoundError):
            self.service.head("acme", "missing.txt")

    def test_exists_and_delete(self) -> None:
        self.assertFalse(self.service.exists("acme", "a.txt"))
        self.service.put("acme", "a.txt", b"x")
        self.assertTrue(self.service.exists("acme", "a.txt"))
        self.assertTrue(self.service.delete("acme", "a.txt"))
        self.assertFalse(self.service.delete("acme", "a.txt"))
        self.assertFalse(self.service.exists("acme", "a.txt"))

    def test_tenant_isolation(self) -> None:
        self.service.put("acme", "shared.txt", b"acme-data")
        self.service.put("globex", "shared.txt", b"globex-data")
        self.assertEqual(self.service.get("acme", "shared.txt"), b"acme-data")
        self.assertEqual(self.service.get("globex", "shared.txt"), b"globex-data")
        self.assertEqual(len(self.service.list("acme").keys), 1)

    def test_put_checksum_verification_success(self) -> None:
        payload = b"verified payload"
        metadata = self.service.put(
            "acme", "check.txt", payload, sha256=sha256_hex(payload)
        )
        self.assertEqual(metadata.etag, sha256_hex(payload))

    def test_put_checksum_verification_case_insensitive(self) -> None:
        payload = b"verified payload"
        self.service.put("acme", "check.txt", payload, sha256=sha256_hex(payload).upper())
        self.assertTrue(self.service.exists("acme", "check.txt"))

    def test_put_checksum_mismatch_blocks_write(self) -> None:
        with self.assertRaises(ChecksumMismatchError) as ctx:
            self.service.put(
                "acme", "check.txt", b"actual", sha256=sha256_hex(b"expected")
            )
        self.assertEqual(ctx.exception.expected, sha256_hex(b"expected"))
        self.assertEqual(ctx.exception.actual, sha256_hex(b"actual"))
        self.assertFalse(self.service.exists("acme", "check.txt"))

    def test_put_invalid_sha_format(self) -> None:
        with self.assertRaises(StorageValidationError):
            self.service.put("acme", "check.txt", b"x", sha256="not-a-digest")

    def test_content_type_guessed_from_extension(self) -> None:
        expected = {
            "a.json": "application/json",
            "a.txt": "text/plain",
            "a.csv": "text/csv",
            "a.html": "text/html",
            "a.png": "image/png",
        }
        for name, content_type in expected.items():
            with self.subTest(name=name):
                metadata = self.service.put("acme", name, b"x")
                self.assertEqual(metadata.content_type, content_type)
        unknown = self.service.put("acme", "blob.unknown-ext-xyz", b"x")
        self.assertEqual(unknown.content_type, "application/octet-stream")

    def test_content_type_override(self) -> None:
        metadata = self.service.put(
            "acme", "data.json", b"{}", content_type="application/vnd.custom+json"
        )
        self.assertEqual(metadata.content_type, "application/vnd.custom+json")

    def test_content_type_override_validated(self) -> None:
        with self.assertRaises(StorageValidationError):
            self.service.put("acme", "a.json", b"{}", content_type="invalid")

    def test_put_custom_metadata(self) -> None:
        metadata = self.service.put(
            "acme", "a.bin", b"x", custom_metadata={"owner": "alice"}
        )
        self.assertEqual(dict(metadata.custom_metadata), {"owner": "alice"})
        self.assertEqual(
            dict(self.service.head("acme", "a.bin").custom_metadata), {"owner": "alice"}
        )

    def test_put_storage_class(self) -> None:
        metadata = self.service.put(
            "acme", "archived.bin", b"x", storage_class=StorageClass.ARCHIVE
        )
        self.assertEqual(metadata.storage_class, StorageClass.ARCHIVE)

    def test_guess_content_type_public_helper(self) -> None:
        self.assertEqual(self.service.guess_content_type("tenants/acme/x.json"), "application/json")
        self.assertEqual(
            self.service.guess_content_type(StorageKey.parse("tenants/acme/noext")),
            "application/octet-stream",
        )

    def test_presign_ttl_property(self) -> None:
        self.assertEqual(self.service.presign_ttl_seconds, 900)

    def test_internal_keys_invisible_to_users(self) -> None:
        self.backend.put(
            StorageKey.parse(
                f"tenants/_internal/{INTERNAL_PATH_PREFIX}/session/parts/00001"
            ),
            b"internal",
        )
        self.assertEqual(self.service.list("acme").keys, ())
        usage = self.service.usage("acme")
        self.assertEqual((usage.objects, usage.bytes), (0, 0))


class CopyMoveTests(ServiceTestBase):
    def test_copy_within_tenant(self) -> None:
        self.service.put(
            "acme",
            "src/data.json",
            b"{\"a\":1}",
            custom_metadata={"owner": "alice"},
        )
        metadata = self.service.copy("acme", "src/data.json", "dst/data.json")
        self.assertEqual(metadata.key.key, "tenants/acme/dst/data.json")
        self.assertEqual(metadata.content_type, "application/json")
        self.assertEqual(dict(metadata.custom_metadata), {"owner": "alice"})
        self.assertEqual(self.service.get("acme", "dst/data.json"), b'{"a":1}')
        self.assertTrue(self.service.exists("acme", "src/data.json"))

    def test_copy_content_type_override(self) -> None:
        self.service.put("acme", "a.json", b"{}")
        metadata = self.service.copy(
            "acme", "a.json", "b.bin", content_type="application/octet-stream"
        )
        self.assertEqual(metadata.content_type, "application/octet-stream")

    def test_copy_missing_source_raises(self) -> None:
        with self.assertRaises(StorageObjectNotFoundError):
            self.service.copy("acme", "missing", "dest")

    def test_copy_cross_tenant_rejected(self) -> None:
        self.service.put("acme", "a.txt", b"x")
        with self.assertRaises(CrossTenantOperationError):
            self.service.copy("acme", "a.txt", "tenants/globex/a.txt")
        with self.assertRaises(CrossTenantOperationError):
            self.service.copy("globex", "tenants/acme/a.txt", "b.txt")

    def test_move_within_tenant(self) -> None:
        self.service.put("acme", "src.txt", b"payload")
        metadata = self.service.move("acme", "src.txt", "dst.txt")
        self.assertEqual(metadata.key.key, "tenants/acme/dst.txt")
        self.assertEqual(self.service.get("acme", "dst.txt"), b"payload")
        self.assertFalse(self.service.exists("acme", "src.txt"))

    def test_move_onto_itself_is_noop(self) -> None:
        self.service.put("acme", "same.txt", b"payload")
        metadata = self.service.move("acme", "same.txt", "tenants/acme/same.txt")
        self.assertEqual(metadata.size, 7)
        self.assertEqual(self.service.get("acme", "same.txt"), b"payload")

    def test_move_missing_source_raises(self) -> None:
        with self.assertRaises(StorageObjectNotFoundError):
            self.service.move("acme", "missing", "dst")

    def test_move_cross_tenant_rejected(self) -> None:
        self.service.put("acme", "a.txt", b"x")
        with self.assertRaises(CrossTenantOperationError):
            self.service.move("acme", "a.txt", "tenants/globex/a.txt")
        self.assertTrue(self.service.exists("acme", "a.txt"))

    def test_copy_respects_quota(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_bytes=5))
        self.service.put("acme", "a.txt", b"12345")
        with self.assertRaises(QuotaExceededError):
            self.service.copy("acme", "a.txt", "b.txt")
        self.assertFalse(self.service.exists("acme", "b.txt"))


class QuotaTests(ServiceTestBase):
    def test_default_quota_is_unlimited(self) -> None:
        quota = self.service.get_quota("acme")
        self.assertIsNone(quota.max_bytes)
        self.assertIsNone(quota.max_objects)
        usage = self.service.usage("acme")
        self.assertIsNone(usage.remaining_bytes)
        self.assertIsNone(usage.remaining_objects)

    def test_quota_validation(self) -> None:
        for kwargs in (
            {"max_bytes": -1},
            {"max_objects": -1},
            {"max_bytes": True},
            {"max_objects": "5"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(StorageValidationError):
                    TenantQuota(**kwargs)  # type: ignore[arg-type]
        with self.assertRaises(StorageValidationError):
            self.service.set_quota("acme", "bad")  # type: ignore[arg-type]

    def test_set_and_get_quota(self) -> None:
        quota = TenantQuota(max_bytes=100, max_objects=2)
        self.service.set_quota("acme", quota)
        self.assertEqual(self.service.get_quota("acme"), quota)
        self.assertEqual(self.service.get_quota("globex").max_bytes, None)

    def test_default_quota_applies_to_new_tenants(self) -> None:
        service = StorageService(
            self.backend,
            clock=self.clock,
            default_quota=TenantQuota(max_objects=1),
        )
        service.put("acme", "a.txt", b"1")
        with self.assertRaises(QuotaExceededError):
            service.put("acme", "b.txt", b"2")
        service.put("globex", "a.txt", b"1")

    def test_usage_accounting(self) -> None:
        self.service.put("acme", "a.txt", b"12345")
        self.service.put("acme", "dir/b.txt", b"123")
        usage = self.service.usage("acme")
        self.assertEqual(usage.objects, 2)
        self.assertEqual(usage.bytes, 8)
        self.assertEqual(usage.tenant, "acme")
        self.service.delete("acme", "a.txt")
        self.assertEqual(self.service.usage("acme").bytes, 3)

    def test_max_objects_exact_boundary_allowed(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_objects=2))
        self.service.put("acme", "a.txt", b"1")
        self.service.put("acme", "b.txt", b"2")
        self.assertEqual(self.service.usage("acme").objects, 2)

    def test_max_objects_boundary_exceeded(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_objects=2))
        self.service.put("acme", "a.txt", b"1")
        self.service.put("acme", "b.txt", b"2")
        with self.assertRaises(QuotaExceededError) as ctx:
            self.service.put("acme", "c.txt", b"3")
        error = ctx.exception
        self.assertEqual(error.resource, "objects")
        self.assertEqual(error.limit, 2)
        self.assertEqual(error.current, 2)
        self.assertEqual(error.projected, 3)
        self.assertEqual(error.tenant, "acme")
        self.assertFalse(self.service.exists("acme", "c.txt"))

    def test_max_objects_overwrite_does_not_count_new_object(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_objects=1))
        self.service.put("acme", "a.txt", b"1")
        self.service.put("acme", "a.txt", b"22")
        self.assertEqual(self.service.usage("acme").objects, 1)

    def test_max_objects_zero_blocks_all_writes(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_objects=0))
        with self.assertRaises(QuotaExceededError) as ctx:
            self.service.put("acme", "a.txt", b"x")
        self.assertEqual(ctx.exception.resource, "objects")

    def test_max_bytes_exact_boundary_allowed(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_bytes=10))
        self.service.put("acme", "a.bin", b"123456")
        self.service.put("acme", "b.bin", b"7890")
        self.assertEqual(self.service.usage("acme").bytes, 10)

    def test_max_bytes_boundary_exceeded(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_bytes=10))
        self.service.put("acme", "a.bin", b"123456")
        with self.assertRaises(QuotaExceededError) as ctx:
            self.service.put("acme", "b.bin", b"78901")
        error = ctx.exception
        self.assertEqual(error.resource, "bytes")
        self.assertEqual(error.limit, 10)
        self.assertEqual(error.current, 6)
        self.assertEqual(error.requested, 5)
        self.assertEqual(error.projected, 11)
        self.assertFalse(self.service.exists("acme", "b.bin"))

    def test_max_bytes_zero_blocks_nonempty_but_allows_empty(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_bytes=0))
        self.service.put("acme", "empty.bin", b"")
        with self.assertRaises(QuotaExceededError):
            self.service.put("acme", "tiny.bin", b"x")

    def test_overwrite_quota_accounts_for_replaced_size(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_bytes=10))
        self.service.put("acme", "a.bin", b"12345678")
        self.service.put("acme", "a.bin", b"1234567890")
        self.assertEqual(self.service.usage("acme").bytes, 10)
        overwrite = self.service.put("acme", "a.bin", b"123")
        self.assertEqual(overwrite.size, 3)
        self.assertEqual(self.service.usage("acme").bytes, 3)

    def test_overwrite_that_exceeds_quota_rejected(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_bytes=10))
        self.service.put("acme", "a.bin", b"12345")
        with self.assertRaises(QuotaExceededError):
            self.service.put("acme", "a.bin", b"12345678901")
        self.assertEqual(self.service.get("acme", "a.bin"), b"12345")

    def test_quota_is_per_tenant(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_objects=1))
        self.service.put("acme", "a.txt", b"1")
        self.service.put("globex", "a.txt", b"1")
        with self.assertRaises(QuotaExceededError):
            self.service.put("acme", "b.txt", b"2")

    def test_quota_shared_across_services_on_same_backend(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_bytes=5))
        self.service.put("acme", "a.bin", b"12345")
        other = StorageService(self.backend, clock=self.clock)
        other.set_quota("acme", TenantQuota(max_bytes=5))
        with self.assertRaises(QuotaExceededError):
            other.put("acme", "b.bin", b"1")

    def test_usage_snapshot_fields(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_bytes=100, max_objects=5))
        self.service.put("acme", "a.bin", b"1234")
        usage = self.service.usage("acme")
        self.assertEqual(usage.remaining_bytes, 96)
        self.assertEqual(usage.remaining_objects, 4)
        payload = usage.to_dict()
        self.assertEqual(payload["bytes"], 4)
        self.assertEqual(payload["quota"], {"max_bytes": 100, "max_objects": 5})


class ListingTests(ServiceTestBase):
    def seed(self) -> None:
        for path in (
            "root.txt",
            "reports/2026/q4.csv",
            "reports/2027/q1.csv",
            "reports/2027/q2.csv",
            "reports/summary.txt",
            "logs/app.log",
        ):
            self.service.put("acme", path, path.encode())
        self.service.put("globex", "other.txt", b"other")

    def test_list_all_sorted(self) -> None:
        self.seed()
        page = self.service.list("acme")
        self.assertIsInstance(page, ListPage)
        self.assertEqual(
            [item.key.key for item in page.keys],
            [
                "tenants/acme/logs/app.log",
                "tenants/acme/reports/2026/q4.csv",
                "tenants/acme/reports/2027/q1.csv",
                "tenants/acme/reports/2027/q2.csv",
                "tenants/acme/reports/summary.txt",
                "tenants/acme/root.txt",
            ],
        )
        self.assertEqual(page.common_prefixes, ())
        self.assertFalse(page.truncated)
        self.assertIsNone(page.next_token)
        self.assertEqual(page.items, page.keys)

    def test_list_prefix(self) -> None:
        self.seed()
        page = self.service.list("acme", prefix="reports/2027/")
        self.assertEqual(
            [item.key.key for item in page.keys],
            [
                "tenants/acme/reports/2027/q1.csv",
                "tenants/acme/reports/2027/q2.csv",
            ],
        )

    def test_list_prefix_without_trailing_slash(self) -> None:
        self.seed()
        page = self.service.list("acme", prefix="reports/2027")
        self.assertEqual(len(page.keys), 2)

    def test_list_prefix_no_matches(self) -> None:
        self.seed()
        page = self.service.list("acme", prefix="nothing/")
        self.assertEqual(page.keys, ())
        self.assertEqual(page.common_prefixes, ())

    def test_list_invalid_prefix(self) -> None:
        for prefix in ("/abs", "../x", "a//b", "a\\b"):
            with self.subTest(prefix=prefix):
                with self.assertRaises(InvalidStorageKeyError):
                    self.service.list("acme", prefix=prefix)

    def test_delimiter_groups_common_prefixes(self) -> None:
        self.seed()
        page = self.service.list("acme", delimiter="/")
        self.assertEqual(
            [item.key.key for item in page.keys], ["tenants/acme/root.txt"]
        )
        self.assertEqual(
            page.common_prefixes, ("logs/", "reports/")
        )

    def test_delimiter_with_prefix(self) -> None:
        self.seed()
        page = self.service.list("acme", prefix="reports/", delimiter="/")
        self.assertEqual(
            [item.key.key for item in page.keys],
            ["tenants/acme/reports/summary.txt"],
        )
        self.assertEqual(
            page.common_prefixes, ("reports/2026/", "reports/2027/")
        )

    def test_delimiter_with_deep_prefix(self) -> None:
        self.seed()
        page = self.service.list("acme", prefix="reports/2027/", delimiter="/")
        self.assertEqual(
            [item.key.key for item in page.keys],
            [
                "tenants/acme/reports/2027/q1.csv",
                "tenants/acme/reports/2027/q2.csv",
            ],
        )
        self.assertEqual(page.common_prefixes, ())

    def test_delimiter_other_character(self) -> None:
        self.service.put("acme", "a-b-c.txt", b"1")
        self.service.put("acme", "a-b-d.txt", b"2")
        page = self.service.list("acme", delimiter="-")
        self.assertEqual(page.keys, ())
        self.assertEqual(page.common_prefixes, ("a-",))

    def test_delimiter_invalid(self) -> None:
        for delimiter in ("", "//", "\\", 5, "--"):
            with self.subTest(delimiter=delimiter):
                with self.assertRaises(StorageValidationError):
                    self.service.list("acme", delimiter=delimiter)  # type: ignore[arg-type]

    def test_max_keys_validation(self) -> None:
        for max_keys in (0, -1, 1001, True, "10"):
            with self.subTest(max_keys=max_keys):
                with self.assertRaises(StorageValidationError):
                    self.service.list("acme", max_keys=max_keys)  # type: ignore[arg-type]

    def test_pagination_across_pages(self) -> None:
        for index in range(7):
            self.service.put("acme", f"item-{index:02d}.txt", str(index).encode())
        seen: list[str] = []
        token = None
        pages = 0
        while True:
            page = self.service.list("acme", max_keys=3, continuation_token=token)
            pages += 1
            seen.extend(item.key.key for item in page.keys)
            if page.next_token is None:
                self.assertFalse(page.truncated)
                break
            self.assertTrue(page.truncated)
            token = page.next_token
        self.assertEqual(pages, 3)
        self.assertEqual(
            seen, [f"tenants/acme/item-{i:02d}.txt" for i in range(7)]
        )

    def test_exact_page_boundary_has_no_next_token(self) -> None:
        for index in range(4):
            self.service.put("acme", f"item-{index}.txt", b"x")
        page = self.service.list("acme", max_keys=4)
        self.assertEqual(len(page.keys), 4)
        self.assertFalse(page.truncated)
        self.assertIsNone(page.next_token)

    def test_continuation_token_is_base64_of_last_key(self) -> None:
        for index in range(3):
            self.service.put("acme", f"item-{index}.txt", b"x")
        page = self.service.list("acme", max_keys=2)
        self.assertIsNotNone(page.next_token)
        decoded = base64.urlsafe_b64decode(
            page.next_token + "=" * (-len(page.next_token) % 4)  # type: ignore[operator]
        )
        payload = json.loads(decoded)
        self.assertEqual(payload["last"], "tenants/acme/item-1.txt")

    def test_pagination_with_delimiter_common_prefixes(self) -> None:
        self.seed()
        seen_keys: list[str] = []
        seen_prefixes: list[str] = []
        token = None
        for _ in range(10):
            page = self.service.list(
                "acme", delimiter="/", max_keys=1, continuation_token=token
            )
            seen_keys.extend(item.key.key for item in page.keys)
            seen_prefixes.extend(page.common_prefixes)
            token = page.next_token
            if token is None:
                break
        self.assertEqual(seen_keys, ["tenants/acme/root.txt"])
        self.assertEqual(seen_prefixes, ["logs/", "reports/"])

    def test_invalid_continuation_tokens(self) -> None:
        self.service.put("acme", "a.txt", b"x")
        for token in ("not-base64!!", "e30", "aGVsbG8", ""):
            with self.subTest(token=token):
                with self.assertRaises(InvalidContinuationTokenError):
                    self.service.list("acme", continuation_token=token)

    def test_token_tenant_and_prefix_mismatch(self) -> None:
        for index in range(3):
            self.service.put("acme", f"a-{index}.txt", b"x")
        token = self.service.list("acme", max_keys=1).next_token
        assert token is not None
        with self.assertRaises(InvalidContinuationTokenError) as ctx:
            self.service.list("globex", continuation_token=token)
        self.assertEqual(ctx.exception.reason, "tenant_mismatch")
        with self.assertRaises(InvalidContinuationTokenError) as ctx:
            self.service.list("acme", prefix="a-", continuation_token=token)
        self.assertEqual(ctx.exception.reason, "prefix_mismatch")
        with self.assertRaises(InvalidContinuationTokenError) as ctx:
            self.service.list("acme", delimiter="/", continuation_token=token)
        self.assertEqual(ctx.exception.reason, "delimiter_mismatch")

    def test_token_with_invalid_cursor(self) -> None:
        forged = base64.urlsafe_b64encode(
            json.dumps(
                {"v": 1, "tenant": "acme", "prefix": "", "delimiter": None, "last": "../x"}
            ).encode()
        ).decode().rstrip("=")
        with self.assertRaises(InvalidContinuationTokenError) as ctx:
            self.service.list("acme", continuation_token=forged)
        self.assertEqual(ctx.exception.reason, "invalid_cursor")

    def test_token_unsupported_version(self) -> None:
        forged = base64.urlsafe_b64encode(
            json.dumps({"v": 2, "tenant": "acme", "prefix": "", "delimiter": None, "last": "tenants/acme/a"}).encode()
        ).decode().rstrip("=")
        with self.assertRaises(InvalidContinuationTokenError) as ctx:
            self.service.list("acme", continuation_token=forged)
        self.assertEqual(ctx.exception.reason, "unsupported_token")

    def test_list_page_to_dict(self) -> None:
        self.service.put("acme", "a.txt", b"x")
        payload = self.service.list("acme").to_dict()
        self.assertEqual(len(payload["keys"]), 1)
        self.assertEqual(payload["next_token"], None)


class PresignTests(ServiceTestBase):
    def test_presign_generates_deterministic_url(self) -> None:
        signed = self.service.presign("acme", "GET", "reports/a.csv", expires_in=60)
        self.assertEqual(signed.method, "GET")
        self.assertEqual(signed.key, "tenants/acme/reports/a.csv")
        self.assertEqual(signed.expires_in, 60)
        self.assertEqual(signed.expires_at, T0 + timedelta(seconds=60))
        self.assertTrue(signed.url.startswith("https://files.example.test/tenants/acme/"))
        self.assertIn(f"signature={signed.signature}", signed.url)
        self.assertIn("expires=", signed.url)
        self.assertEqual(len(signed.signature), 64)

    def test_presign_default_ttl(self) -> None:
        signed = self.service.presign("acme", "PUT", "a.txt")
        self.assertEqual(signed.expires_in, 900)

    def test_presign_signature_matches_hmac_spec(self) -> None:
        signed = self.service.presign("acme", "GET", "a.txt", expires_in=10)
        import hashlib
        import hmac

        epoch = int((T0 + timedelta(seconds=10)).timestamp())
        expected = hmac.new(
            b"super-secret-key",
            f"GET\ntenants/acme/a.txt\n{epoch}".encode(),
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(signed.signature, expected)

    def test_presign_verify_success(self) -> None:
        signed = self.service.presign("acme", "GET", "a.txt", expires_in=60)
        self.assertTrue(
            self.service.verify_presigned(
                "acme", "GET", "a.txt", signed.signature, signed.expires_at
            )
        )

    def test_presign_verify_with_epoch_int(self) -> None:
        signed = self.service.presign("acme", "PUT", "a.txt", expires_in=60)
        epoch = int(signed.expires_at.timestamp())
        self.assertTrue(
            self.service.verify_presigned(
                "acme", "PUT", "a.txt", signed.signature, epoch
            )
        )

    def test_presign_verify_all_methods(self) -> None:
        for method in ("GET", "PUT", "DELETE"):
            with self.subTest(method=method):
                signed = self.service.presign("acme", method, "a.txt", expires_in=60)
                self.assertTrue(
                    self.service.verify_presigned(
                        "acme", method, "a.txt", signed.signature, signed.expires_at
                    )
                )

    def test_presign_tamper_signature(self) -> None:
        signed = self.service.presign("acme", "GET", "a.txt", expires_in=60)
        tampered = ("0" if signed.signature[0] != "0" else "1") + signed.signature[1:]
        with self.assertRaises(PresignError) as ctx:
            self.service.verify_presigned(
                "acme", "GET", "a.txt", tampered, signed.expires_at
            )
        self.assertEqual(ctx.exception.reason, "signature_mismatch")

    def test_presign_tamper_key(self) -> None:
        signed = self.service.presign("acme", "GET", "a.txt", expires_in=60)
        with self.assertRaises(PresignError) as ctx:
            self.service.verify_presigned(
                "acme", "GET", "b.txt", signed.signature, signed.expires_at
            )
        self.assertEqual(ctx.exception.reason, "signature_mismatch")

    def test_presign_tamper_expiry(self) -> None:
        signed = self.service.presign("acme", "GET", "a.txt", expires_in=60)
        later = int(signed.expires_at.timestamp()) + 1
        with self.assertRaises(PresignError):
            self.service.verify_presigned(
                "acme", "GET", "a.txt", signed.signature, later
            )

    def test_presign_method_mismatch(self) -> None:
        signed = self.service.presign("acme", "GET", "a.txt", expires_in=60)
        with self.assertRaises(PresignError) as ctx:
            self.service.verify_presigned(
                "acme", "DELETE", "a.txt", signed.signature, signed.expires_at
            )
        self.assertEqual(ctx.exception.reason, "signature_mismatch")

    def test_presign_expiry(self) -> None:
        signed = self.service.presign("acme", "GET", "a.txt", expires_in=10)
        self.clock.advance(seconds=11)
        with self.assertRaises(PresignError) as ctx:
            self.service.verify_presigned(
                "acme", "GET", "a.txt", signed.signature, signed.expires_at
            )
        self.assertEqual(ctx.exception.reason, "expired")

    def test_presign_expiry_boundary_not_expired(self) -> None:
        signed = self.service.presign("acme", "GET", "a.txt", expires_in=10)
        self.clock.advance(seconds=10)
        self.assertTrue(
            self.service.verify_presigned(
                "acme", "GET", "a.txt", signed.signature, signed.expires_at
            )
        )

    def test_presign_verify_explicit_now(self) -> None:
        signed = self.service.presign("acme", "GET", "a.txt", expires_in=60)
        with self.assertRaises(PresignError):
            self.service.verify_presigned(
                "acme",
                "GET",
                "a.txt",
                signed.signature,
                signed.expires_at,
                now=T0 + timedelta(hours=1),
            )

    def test_presign_conflicting_secret_fails(self) -> None:
        signed = self.service.presign("acme", "GET", "a.txt")
        other = StorageService(
            self.backend, clock=self.clock, presign_secret="different-secret"
        )
        with self.assertRaises(PresignError):
            other.verify_presigned(
                "acme", "GET", "a.txt", signed.signature, signed.expires_at
            )

    def test_presign_requires_secret(self) -> None:
        service = StorageService(self.backend, clock=self.clock)
        with self.assertRaises(PresignError) as ctx:
            service.presign("acme", "GET", "a.txt")
        self.assertEqual(ctx.exception.reason, "missing_secret")
        with self.assertRaises(PresignError):
            service.verify_presigned("acme", "GET", "a.txt", "sig", 12345)

    def test_presign_unsupported_method(self) -> None:
        for method in ("POST", "PATCH", "", 5):
            with self.subTest(method=method):
                with self.assertRaises(PresignError) as ctx:
                    self.service.presign("acme", method, "a.txt")  # type: ignore[arg-type]
                self.assertEqual(ctx.exception.reason, "unsupported_method")

    def test_presign_invalid_ttl(self) -> None:
        for ttl in (0, -5, 7 * 86400 + 1, True, "60"):
            with self.subTest(ttl=ttl):
                with self.assertRaises(StorageValidationError):
                    self.service.presign("acme", "GET", "a.txt", expires_in=ttl)  # type: ignore[arg-type]

    def test_presign_cross_tenant_key_rejected(self) -> None:
        with self.assertRaises(CrossTenantOperationError):
            self.service.presign("acme", "GET", "tenants/globex/a.txt")

    def test_presign_invalid_expiry_type(self) -> None:
        signed = self.service.presign("acme", "GET", "a.txt")
        with self.assertRaises(PresignError) as ctx:
            self.service.verify_presigned(
                "acme", "GET", "a.txt", signed.signature, "soon"  # type: ignore[arg-type]
            )
        self.assertEqual(ctx.exception.reason, "invalid_expiry")

    def test_presign_descriptor_to_dict(self) -> None:
        payload = self.service.presign("acme", "GET", "a.txt").to_dict()
        self.assertEqual(payload["method"], "GET")
        self.assertIn("expires_at", payload)

    def test_presign_service_rejects_bad_config(self) -> None:
        with self.assertRaises(StorageValidationError):
            StorageService(self.backend, presign_secret=123)  # type: ignore[arg-type]
        with self.assertRaises(StorageValidationError):
            StorageService(self.backend, presign_ttl_seconds=0)


class LifecycleTests(ServiceTestBase):
    def test_rule_validation(self) -> None:
        with self.assertRaises(StorageValidationError):
            LifecycleRule()
        with self.assertRaises(StorageValidationError):
            LifecycleRule(expire_after_days=-1)
        with self.assertRaises(StorageValidationError):
            LifecycleRule(expire_after_days=True)  # type: ignore[arg-type]
        with self.assertRaises(StorageValidationError):
            LifecycleRule(expire_after_days=1, target_storage_class=StorageClass.STANDARD)
        with self.assertRaises(InvalidStorageKeyError):
            LifecycleRule(prefix="../bad", expire_after_days=1)
        with self.assertRaises(StorageValidationError):
            self.service.add_lifecycle_rule("acme", "bad")  # type: ignore[arg-type]

    def test_expire_objects_older_than_days(self) -> None:
        self.service.put("acme", "tmp/old.txt", b"old")
        self.clock.advance(days=31)
        self.service.put("acme", "tmp/new.txt", b"new")
        self.service.add_lifecycle_rule(
            "acme", LifecycleRule(prefix="tmp/", expire_after_days=30)
        )
        results = self.service.run_lifecycle()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].action, LifecycleAction.EXPIRE)
        self.assertEqual(results[0].key.key, "tenants/acme/tmp/old.txt")
        self.assertFalse(self.service.exists("acme", "tmp/old.txt"))
        self.assertTrue(self.service.exists("acme", "tmp/new.txt"))

    def test_expire_boundary_exactly_n_days(self) -> None:
        self.service.put("acme", "tmp/a.txt", b"old")
        self.service.add_lifecycle_rule(
            "acme", LifecycleRule(prefix="tmp/", expire_after_days=10)
        )
        self.clock.advance(days=9, hours=23)
        self.assertEqual(self.service.run_lifecycle(), ())
        self.clock.advance(hours=1)
        results = self.service.run_lifecycle()
        self.assertEqual(len(results), 1)

    def test_expire_uses_explicit_now(self) -> None:
        self.service.put("acme", "tmp/a.txt", b"old")
        self.service.add_lifecycle_rule(
            "acme", LifecycleRule(prefix="tmp/", expire_after_days=5)
        )
        self.assertEqual(self.service.run_lifecycle(now=T0 + timedelta(days=6)).__len__(), 1)

    def test_prefix_rule_does_not_match_other_objects(self) -> None:
        self.service.put("acme", "keep/a.txt", b"keep")
        self.service.put("acme", "tmp/a.txt", b"tmp")
        self.service.add_lifecycle_rule(
            "acme", LifecycleRule(prefix="tmp/", expire_after_days=0)
        )
        results = self.service.run_lifecycle(now=T0 + timedelta(seconds=1))
        self.assertEqual([r.key.key for r in results], ["tenants/acme/tmp/a.txt"])
        self.assertTrue(self.service.exists("acme", "keep/a.txt"))

    def test_transition_marks_archive(self) -> None:
        self.service.put("acme", "logs/a.log", b"log-data")
        self.clock.advance(days=8)
        self.service.add_lifecycle_rule(
            "acme",
            LifecycleRule(prefix="logs/", transition_after_days=7),
        )
        results = self.service.run_lifecycle()
        self.assertEqual(len(results), 1)
        action = results[0]
        self.assertEqual(action.action, LifecycleAction.TRANSITION)
        self.assertEqual(action.previous_storage_class, StorageClass.STANDARD)
        self.assertEqual(action.new_storage_class, StorageClass.ARCHIVE)
        metadata = self.service.head("acme", "logs/a.log")
        self.assertEqual(metadata.storage_class, StorageClass.ARCHIVE)
        self.assertEqual(self.service.get("acme", "logs/a.log"), b"log-data")
        self.assertEqual(metadata.etag, sha256_hex(b"log-data"))

    def test_transition_only_once(self) -> None:
        self.service.put("acme", "logs/a.log", b"log-data")
        self.clock.advance(days=8)
        self.service.add_lifecycle_rule(
            "acme", LifecycleRule(prefix="logs/", transition_after_days=7)
        )
        self.assertEqual(len(self.service.run_lifecycle()), 1)
        self.assertEqual(self.service.run_lifecycle(), ())

    def test_expire_takes_precedence_over_transition(self) -> None:
        self.service.put("acme", "logs/a.log", b"log-data")
        self.clock.advance(days=40)
        self.service.add_lifecycle_rule(
            "acme",
            LifecycleRule(
                prefix="logs/", transition_after_days=7, expire_after_days=30
            ),
        )
        results = self.service.run_lifecycle()
        self.assertEqual([r.action for r in results], [LifecycleAction.EXPIRE])
        self.assertFalse(self.service.exists("acme", "logs/a.log"))

    def test_transition_then_expire_on_later_sweep(self) -> None:
        self.service.put("acme", "logs/a.log", b"log-data")
        self.clock.advance(days=10)
        self.service.add_lifecycle_rule(
            "acme",
            LifecycleRule(prefix="logs/", transition_after_days=7, expire_after_days=30),
        )
        first = self.service.run_lifecycle()
        self.assertEqual([r.action for r in first], [LifecycleAction.TRANSITION])
        self.clock.advance(days=25)
        second = self.service.run_lifecycle()
        self.assertEqual([r.action for r in second], [LifecycleAction.EXPIRE])
        self.assertFalse(self.service.exists("acme", "logs/a.log"))

    def test_more_specific_prefix_wins(self) -> None:
        self.service.put("acme", "logs/important/a.log", b"important")
        self.service.put("acme", "logs/other.log", b"other")
        self.service.add_lifecycle_rule(
            "acme", LifecycleRule(prefix="logs/", expire_after_days=1)
        )
        self.service.add_lifecycle_rule(
            "acme",
            LifecycleRule(prefix="logs/important/", transition_after_days=1),
        )
        self.clock.advance(days=2)
        results = self.service.run_lifecycle()
        actions = {r.key.key: r.action for r in results}
        self.assertEqual(
            actions,
            {
                "tenants/acme/logs/other.log": LifecycleAction.EXPIRE,
                "tenants/acme/logs/important/a.log": LifecycleAction.TRANSITION,
            },
        )

    def test_lifecycle_scoped_per_tenant(self) -> None:
        self.service.put("acme", "tmp/a.txt", b"a")
        self.service.put("globex", "tmp/a.txt", b"g")
        self.service.add_lifecycle_rule(
            "acme", LifecycleRule(prefix="tmp/", expire_after_days=0)
        )
        self.service.run_lifecycle(now=T0 + timedelta(seconds=1))
        self.assertFalse(self.service.exists("acme", "tmp/a.txt"))
        self.assertTrue(self.service.exists("globex", "tmp/a.txt"))

    def test_list_lifecycle_rules(self) -> None:
        rule = LifecycleRule(prefix="tmp/", expire_after_days=1)
        self.service.add_lifecycle_rule("acme", rule)
        self.assertEqual(self.service.list_lifecycle_rules("acme"), (rule,))
        self.assertEqual(self.service.list_lifecycle_rules("globex"), ())

    def test_lifecycle_rule_roundtrip_and_result_to_dict(self) -> None:
        rule = LifecycleRule(
            prefix="logs/", transition_after_days=3, expire_after_days=30
        )
        self.assertEqual(LifecycleRule.from_dict(rule.to_dict()), rule)
        self.service.put("acme", "logs/a.log", b"data")
        self.service.add_lifecycle_rule("acme", rule)
        result = self.service.run_lifecycle(now=T0 + timedelta(days=4))[0]
        payload = result.to_dict()
        self.assertEqual(payload["action"], "transition")
        self.assertEqual(payload["new_storage_class"], "ARCHIVE")

    def test_no_rules_returns_empty(self) -> None:
        self.service.put("acme", "a.txt", b"x")
        self.assertEqual(self.service.run_lifecycle(now=T0 + timedelta(days=365)), ())

    def test_zero_day_rules_apply_immediately(self) -> None:
        self.service.put("acme", "tmp/a.txt", b"x")
        self.service.add_lifecycle_rule(
            "acme", LifecycleRule(prefix="tmp/", expire_after_days=0)
        )
        self.assertEqual(len(self.service.run_lifecycle(now=T0)), 1)


class StateRoundTripTests(ServiceTestBase):
    def populate(self, service: StorageService) -> None:
        service.put(
            "acme",
            "reports/a.csv",
            b"a,b\n",
            content_type="text/csv",
            custom_metadata={"owner": "alice"},
        )
        service.put("acme", "reports/b.csv", b"c,d\n")
        service.put("globex", "secret.bin", b"987654321")
        service.set_quota("acme", TenantQuota(max_bytes=1000, max_objects=10))
        service.set_quota("globex", TenantQuota(max_bytes=5))
        service.add_lifecycle_rule(
            "acme",
            LifecycleRule(prefix="reports/", transition_after_days=7, expire_after_days=30),
        )
        service.add_lifecycle_rule(
            "globex", LifecycleRule(prefix="secret", expire_after_days=90)
        )

    def test_export_state_shape(self) -> None:
        self.populate(self.service)
        state = self.service.export_state()
        self.assertEqual(state["format"], STATE_FORMAT)
        self.assertEqual(state["version"], STATE_VERSION)
        self.assertEqual(state["quotas"]["acme"], {"max_bytes": 1000, "max_objects": 10})
        self.assertEqual(len(state["objects"]), 3)
        self.assertEqual(len(state["lifecycle_rules"]["acme"]), 1)
        self.assertNotIn("data", state["objects"][0])
        self.assertNotIn("bytes", state["objects"][0])

    def test_export_state_excludes_object_bytes(self) -> None:
        self.service.put("acme", "secret.bin", b"top-secret-bytes")
        text = self.service.export_state_json()
        self.assertNotIn("top-secret-bytes", text)
        self.assertIn("tenants/acme/secret.bin", text)

    def test_export_import_roundtrip_json(self) -> None:
        self.populate(self.service)
        exported = self.service.export_state_json()
        target = StorageService(InMemoryBackend(), clock=self.clock)
        count = target.import_state(exported)
        self.assertEqual(count, 3)
        self.assertEqual(
            target.get_quota("acme"), TenantQuota(max_bytes=1000, max_objects=10)
        )
        self.assertEqual(
            target.list_lifecycle_rules("acme"),
            (
                LifecycleRule(
                    prefix="reports/", transition_after_days=7, expire_after_days=30
                ),
            ),
        )
        restored_meta = target.head("acme", "reports/a.csv")
        original_meta = self.service.head("acme", "reports/a.csv")
        self.assertEqual(restored_meta, original_meta)
        self.assertEqual(restored_meta.custom_metadata["owner"], "alice")
        self.assertEqual(
            target.export_state()["objects"],
            self.service.export_state()["objects"],
        )

    def test_import_state_from_mapping(self) -> None:
        self.populate(self.service)
        state = self.service.export_state()
        target = StorageService(InMemoryBackend(), clock=self.clock)
        self.assertEqual(target.import_state(state), 3)
        self.assertEqual(target.head("globex", "secret.bin").size, 9)

    def test_import_replaces_existing_config(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_bytes=1))
        target = StorageService(InMemoryBackend(), clock=self.clock)
        target.set_quota("acme", TenantQuota(max_bytes=999))
        target.add_lifecycle_rule("acme", LifecycleRule(expire_after_days=1))
        state = self.service.export_state()
        target.import_state(state)
        self.assertEqual(target.get_quota("acme"), TenantQuota(max_bytes=1))
        self.assertEqual(target.list_lifecycle_rules("acme"), ())

    def test_import_metadata_without_bytes_keeps_quota_enforcement(self) -> None:
        self.populate(self.service)
        target = StorageService(InMemoryBackend(), clock=self.clock)
        target.import_state(self.service.export_state())
        self.assertEqual(target.usage("globex").bytes, 9)
        with self.assertRaises(QuotaExceededError):
            target.put("globex", "more.bin", b"1")

    def test_import_rejects_invalid_payloads(self) -> None:
        valid = self.service.export_state()
        bad_payloads = [
            "not json",
            [],
            {**valid, "format": "other"},
            {**valid, "version": 99},
            {**valid, "unexpected": True},
            {**valid, "quotas": []},
            {**valid, "lifecycle_rules": []},
            {**valid, "objects": {}},
            {**valid, "default_quota": {"max_bytes": -1}},
            {**valid, "quotas": {"acme": {"max_objects": -1}}},
            {**valid, "quotas": {5: {}}},
            {**valid, "lifecycle_rules": {"acme": "bad"}},
            {**valid, "lifecycle_rules": {"acme": [{"prefix": "../bad", "expire_after_days": 1}]}},
            {**valid, "objects": [{"key": "bad"}]},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(StorageSerializationError):
                    StorageService(InMemoryBackend()).import_state(payload)  # type: ignore[arg-type]

    def test_import_quota_from_dict_rejects_unknown_fields(self) -> None:
        with self.assertRaises(StorageSerializationError):
            TenantQuota.from_dict({"max_bytes": 1, "extra": 2})
        with self.assertRaises(StorageSerializationError):
            LifecycleRule.from_dict({"prefix": "a/", "expire_after_days": 1, "x": 2})
        with self.assertRaises(StorageSerializationError):
            LifecycleRule.from_dict({"prefix": "a/"})

    def test_lifecycle_rules_roundtrip_via_import(self) -> None:
        rule_a = LifecycleRule(prefix="a/", expire_after_days=1)
        rule_b = LifecycleRule(prefix="b/", transition_after_days=2)
        self.service.add_lifecycle_rule("acme", rule_a)
        self.service.add_lifecycle_rule("acme", rule_b)
        state = json.loads(self.service.export_state_json())
        target = StorageService(InMemoryBackend(), clock=self.clock)
        target.import_state(state)
        self.assertEqual(target.list_lifecycle_rules("acme"), (rule_a, rule_b))


class DiskServiceTests(ServiceTestBase):
    def make_backend(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        return LocalDiskBackend(self._tmp.name)

    def test_disk_service_end_to_end(self) -> None:
        self.service.set_quota("acme", TenantQuota(max_bytes=20, max_objects=2))
        self.service.put("acme", "dir/a.json", b'{"ok":true}')
        self.service.put("acme", "dir/b.txt", b"hello")
        self.assertEqual(self.service.get("acme", "dir/a.json"), b'{"ok":true}')
        self.assertEqual(len(self.service.list("acme", delimiter="/").common_prefixes), 1)
        with self.assertRaises(QuotaExceededError):
            self.service.put("acme", "dir/c.txt", b"x")
        self.service.delete("acme", "dir/b.txt")
        self.service.put("acme", "dir/c.txt", b"x")
        self.assertEqual(self.service.usage("acme").objects, 2)

    def test_disk_presign_and_lifecycle(self) -> None:
        signed = self.service.presign("acme", "PUT", "dir/a.txt", expires_in=30)
        self.assertTrue(
            self.service.verify_presigned(
                "acme", "PUT", "dir/a.txt", signed.signature, signed.expires_at
            )
        )
        self.service.put("acme", "old/a.txt", b"old")
        self.service.add_lifecycle_rule(
            "acme", LifecycleRule(prefix="old/", expire_after_days=1)
        )
        self.clock.advance(days=2)
        self.assertEqual(
            self.service.run_lifecycle()[0].action, LifecycleAction.EXPIRE
        )
        self.assertEqual(self.service.list("acme").keys, ())

    def test_disk_export_import_roundtrip(self) -> None:
        self.service.put("acme", "a.txt", b"content", custom_metadata={"v": "1"})
        self.service.set_quota("acme", TenantQuota(max_objects=3))
        state = self.service.export_state_json()
        target = StorageService(InMemoryBackend(), clock=self.clock)
        target.import_state(state)
        metadata = target.head("acme", "a.txt")
        self.assertEqual(metadata.size, 7)
        self.assertEqual(dict(metadata.custom_metadata), {"v": "1"})
        self.assertEqual(target.get_quota("acme").max_objects, 3)


if __name__ == "__main__":
    unittest.main()

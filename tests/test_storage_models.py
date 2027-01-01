"""Tests for storage keys, metadata, checksums, and upload sessions."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from types import MappingProxyType

from flowforge.storage.errors import (
    InvalidStorageKeyError,
    StorageSerializationError,
    StorageValidationError,
)
from flowforge.storage.models import (
    KEY_PREFIX,
    MAX_CUSTOM_METADATA_BYTES,
    MAX_CUSTOM_METADATA_ENTRIES,
    MAX_CUSTOM_METADATA_KEY_LENGTH,
    MAX_CUSTOM_METADATA_VALUE_LENGTH,
    MAX_KEY_LENGTH,
    MAX_PARTS,
    MAX_PART_SIZE,
    MIN_PART_SIZE,
    ObjectMetadata,
    StorageClass,
    StorageKey,
    UploadPart,
    UploadSession,
    freeze_metadata,
    normalize_sha256,
    normalize_utc,
    parse_utc,
    resolve_clock,
    sha256_hex,
    validate_content_type,
    validate_key_string,
    validate_relative_prefix,
)


class FixedClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


class StorageKeyValidationTests(unittest.TestCase):
    def test_valid_simple_key(self) -> None:
        key = StorageKey.parse("tenants/acme/reports/2027/q1.csv")
        self.assertEqual(key.tenant, "acme")
        self.assertEqual(key.path, "reports/2027/q1.csv")
        self.assertEqual(key.key, "tenants/acme/reports/2027/q1.csv")
        self.assertEqual(key.basename, "q1.csv")
        self.assertEqual(key.parts, ("reports", "2027", "q1.csv"))
        self.assertEqual(str(key), key.key)

    def test_valid_minimal_key(self) -> None:
        key = StorageKey.parse("tenants/t1/file.bin")
        self.assertEqual(key.path, "file.bin")

    def test_valid_tenant_with_hyphen_and_underscore(self) -> None:
        key = StorageKey.parse("tenants/acme-org_2/a")
        self.assertEqual(key.tenant, "acme-org_2")

    def test_valid_segment_with_spaces_dots_and_unicode(self) -> None:
        key = StorageKey.parse("tenants/acme/a b/c.d/数据.txt")
        self.assertEqual(key.path, "a b/c.d/数据.txt")

    def test_valid_segment_at_max_length(self) -> None:
        segment = "a" * 255
        key = StorageKey.parse(f"tenants/acme/{segment}")
        self.assertEqual(len(key.basename), 255)

    def test_valid_key_at_max_total_length(self) -> None:
        prefix = "tenants/acme/"
        remaining = MAX_KEY_LENGTH - len(prefix)
        path = ("a" * 255 + "/") * (remaining // 256) + "a" * (
            remaining % 256
        )
        self.assertEqual(len(prefix + path), MAX_KEY_LENGTH)
        self.assertEqual(StorageKey.parse(prefix + path).key, prefix + path)

    def test_invalid_empty_key(self) -> None:
        with self.assertRaises(InvalidStorageKeyError) as ctx:
            StorageKey.parse("")
        self.assertEqual(ctx.exception.reason, "key must not be empty")

    def test_invalid_non_string_keys(self) -> None:
        for value in (None, 1, b"tenants/a/b", ["tenants/a/b"]):
            with self.subTest(value=value):
                with self.assertRaises(InvalidStorageKeyError):
                    StorageKey.parse(value)

    def test_invalid_absolute_key(self) -> None:
        with self.assertRaises(InvalidStorageKeyError) as ctx:
            StorageKey.parse("/tenants/acme/file")
        self.assertIn("absolute", ctx.exception.reason)

    def test_invalid_backslash(self) -> None:
        with self.assertRaises(InvalidStorageKeyError):
            StorageKey.parse("tenants/acme/dir\\file")

    def test_invalid_parent_traversal(self) -> None:
        for raw in (
            "tenants/acme/../secret",
            "tenants/acme/a/../../b",
            "tenants/../acme/file",
            "tenants/acme/..",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidStorageKeyError):
                    StorageKey.parse(raw)

    def test_invalid_single_dot_segment(self) -> None:
        with self.assertRaises(InvalidStorageKeyError):
            StorageKey.parse("tenants/acme/./file")

    def test_invalid_double_slash(self) -> None:
        with self.assertRaises(InvalidStorageKeyError) as ctx:
            StorageKey.parse("tenants/acme/a//b")
        self.assertEqual(ctx.exception.reason, "empty path segment")

    def test_invalid_trailing_slash(self) -> None:
        with self.assertRaises(InvalidStorageKeyError) as ctx:
            StorageKey.parse("tenants/acme/a/")
        self.assertIn("trailing", ctx.exception.reason)

    def test_invalid_prefix_only(self) -> None:
        for raw in ("tenants", "tenants/", "tenants/acme", "tenants/acme/"):
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidStorageKeyError):
                    StorageKey.parse(raw)

    def test_invalid_missing_tenants_root(self) -> None:
        with self.assertRaises(InvalidStorageKeyError) as ctx:
            StorageKey.parse("acme/file.txt")
        self.assertIn("tenants/<tenant>/<path>", ctx.exception.reason)

    def test_invalid_wrong_root_prefix(self) -> None:
        with self.assertRaises(InvalidStorageKeyError):
            StorageKey.parse("tenant/acme/file.txt")

    def test_invalid_control_characters(self) -> None:
        for char in ("\x00", "\n", "\r", "\t", "\x1f", "\x7f"):
            with self.subTest(char=repr(char)):
                with self.assertRaises(InvalidStorageKeyError):
                    StorageKey.parse(f"tenants/acme/file{char}name")

    def test_invalid_tenant_identifiers(self) -> None:
        for tenant in ("-acme", "ac me", "ac.me", "a" * 64, ""):
            with self.subTest(tenant=tenant):
                with self.assertRaises(InvalidStorageKeyError):
                    StorageKey.parse(f"tenants/{tenant}/file")

    def test_invalid_segment_too_long(self) -> None:
        with self.assertRaises(InvalidStorageKeyError) as ctx:
            StorageKey.parse(f"tenants/acme/{'a' * 256}")
        self.assertIn("maximum length", ctx.exception.reason)

    def test_invalid_key_too_long(self) -> None:
        raw = "tenants/acme/" + "/".join(["a" * 200] * 6)
        self.assertGreater(len(raw), MAX_KEY_LENGTH)
        with self.assertRaises(InvalidStorageKeyError) as ctx:
            StorageKey.parse(raw)
        self.assertIn("maximum length", ctx.exception.reason)

    def test_constructor_validates_fields(self) -> None:
        key = StorageKey(tenant="acme", path="a/b")
        self.assertEqual(key.key, f"{KEY_PREFIX}/acme/a/b")
        with self.assertRaises(InvalidStorageKeyError):
            StorageKey(tenant="bad tenant", path="a")
        with self.assertRaises(InvalidStorageKeyError):
            StorageKey(tenant="acme", path="")
        with self.assertRaises(InvalidStorageKeyError):
            StorageKey(tenant="acme", path="../escape")

    def test_from_tenant_path(self) -> None:
        self.assertEqual(
            StorageKey.from_tenant_path("acme", "reports/a.csv").key,
            "tenants/acme/reports/a.csv",
        )
        with self.assertRaises(InvalidStorageKeyError):
            StorageKey.from_tenant_path("acme", "/absolute")
        with self.assertRaises(InvalidStorageKeyError):
            StorageKey.from_tenant_path("acme", "a/../b")

    def test_keys_are_hashable_and_ordered(self) -> None:
        first = StorageKey.parse("tenants/acme/a")
        second = StorageKey.parse("tenants/acme/b")
        self.assertEqual(len({first, second}), 2)
        self.assertLess(first, second)

    def test_validate_key_string_returns_pair(self) -> None:
        self.assertEqual(validate_key_string("tenants/acme/a/b"), ("acme", "a/b"))

    def test_error_has_structured_attributes(self) -> None:
        with self.assertRaises(InvalidStorageKeyError) as ctx:
            StorageKey.parse("bad")
        error = ctx.exception
        self.assertEqual(error.key, "bad")
        self.assertIn("reason", error.details)
        self.assertEqual(error.code, "INVALID_STORAGE_KEY")


class PrefixAndUtilityTests(unittest.TestCase):
    def test_valid_relative_prefixes(self) -> None:
        for prefix in ("", "reports/", "reports/2027/", "file.txt"):
            with self.subTest(prefix=prefix):
                self.assertEqual(validate_relative_prefix(prefix), prefix)

    def test_invalid_relative_prefixes(self) -> None:
        for prefix in ("/abs", "a\\\\b", "a//b", "../x", "a/./b", "bad\x00"):
            with self.subTest(prefix=prefix):
                with self.assertRaises(InvalidStorageKeyError):
                    validate_relative_prefix(prefix)

    def test_sha256_helpers(self) -> None:
        digest = sha256_hex(b"hello")
        self.assertEqual(len(digest), 64)
        self.assertEqual(normalize_sha256(digest.upper()), digest)
        for bad in ("", "abc", "z" * 64, None, 123):
            with self.subTest(value=bad):
                with self.assertRaises(StorageValidationError):
                    normalize_sha256(bad)

    def test_utc_helpers(self) -> None:
        naive = datetime(2027, 1, 1, 12, 0, 0)
        self.assertEqual(normalize_utc(naive, field_name="t").tzinfo, timezone.utc)
        self.assertEqual(
            parse_utc("2027-01-01T12:00:00Z", field_name="t"),
            datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc),
        )
        for bad in ("not-a-date", "2027-01-01T12:00:00", 5, None):
            with self.subTest(value=bad):
                with self.assertRaises(StorageSerializationError):
                    parse_utc(bad, field_name="t")
        with self.assertRaises(StorageValidationError):
            normalize_utc("2027-01-01", field_name="t")

    def test_resolve_clock(self) -> None:
        moment = datetime(2027, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(resolve_clock(lambda: moment)(), moment)
        self.assertEqual(resolve_clock(FixedClock(moment))(), moment)
        with self.assertRaises(StorageValidationError):
            resolve_clock(object())

    def test_validate_content_type(self) -> None:
        self.assertEqual(validate_content_type(" text/plain "), "text/plain")
        for bad in ("", "text", "text/", "/plain", "a\r\nb/c", None, 3, "x" * 300 + "/y"):
            with self.subTest(value=bad):
                with self.assertRaises(StorageValidationError):
                    validate_content_type(bad)


class MetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        self.key = StorageKey.parse("tenants/acme/a.txt")
        self.digest = sha256_hex(b"abc")
        self.now = datetime(2027, 1, 1, tzinfo=timezone.utc)

    def make(self, **overrides: object) -> ObjectMetadata:
        params: dict[str, object] = {
            "key": self.key,
            "size": 3,
            "content_type": "text/plain",
            "etag": self.digest,
            "created_at": self.now,
        }
        params.update(overrides)
        return ObjectMetadata(**params)  # type: ignore[arg-type]

    def test_metadata_defaults_and_roundtrip(self) -> None:
        meta = self.make(custom_metadata={"owner": "alice"})
        self.assertEqual(meta.updated_at, self.now)
        self.assertEqual(meta.storage_class, StorageClass.STANDARD)
        self.assertIsInstance(meta.custom_metadata, MappingProxyType)
        restored = ObjectMetadata.from_dict(meta.to_dict())
        self.assertEqual(restored, meta)

    def test_metadata_storage_class_archive_roundtrip(self) -> None:
        meta = self.make(storage_class=StorageClass.ARCHIVE)
        self.assertEqual(meta.to_dict()["storage_class"], "ARCHIVE")
        self.assertEqual(ObjectMetadata.from_dict(meta.to_dict()), meta)

    def test_metadata_with_class_updates_timestamp(self) -> None:
        later = self.now + timedelta(hours=1)
        updated = self.make().with_class(StorageClass.ARCHIVE, updated_at=later)
        self.assertEqual(updated.storage_class, StorageClass.ARCHIVE)
        self.assertEqual(updated.updated_at, later)
        self.assertEqual(updated.created_at, self.now)

    def test_metadata_accepts_string_storage_class(self) -> None:
        meta = self.make(storage_class="ARCHIVE")
        self.assertIs(meta.storage_class, StorageClass.ARCHIVE)

    def test_metadata_rejects_invalid_storage_class(self) -> None:
        with self.assertRaises(StorageValidationError):
            self.make(storage_class="GLACIER")

    def test_metadata_rejects_invalid_fields(self) -> None:
        cases: list[dict[str, object]] = [
            {"key": "tenants/acme/a"},
            {"size": -1},
            {"size": True},
            {"size": "3"},
            {"content_type": "bad"},
            {"etag": "xyz"},
            {"updated_at": self.now - timedelta(seconds=1)},
            {"created_at": "2027-01-01"},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                with self.assertRaises(StorageValidationError):
                    self.make(**overrides)

    def test_metadata_to_dict_shape(self) -> None:
        payload = self.make().to_dict()
        self.assertEqual(
            set(payload),
            {
                "key",
                "size",
                "content_type",
                "etag",
                "created_at",
                "updated_at",
                "custom_metadata",
                "storage_class",
            },
        )

    def test_metadata_from_dict_rejects_bad_payloads(self) -> None:
        with self.assertRaises(StorageSerializationError):
            ObjectMetadata.from_dict({"key": self.key.key, "unknown": 1})  # type: ignore[arg-type]
        with self.assertRaises(StorageSerializationError):
            ObjectMetadata.from_dict({"key": "bad", "size": 1})  # type: ignore[arg-type]
        with self.assertRaises(StorageSerializationError):
            ObjectMetadata.from_dict({"key": self.key.key, "size": 1, "content_type": "text/plain", "etag": self.digest, "created_at": "2027-01-01T00:00:00Z", "custom_metadata": []})  # type: ignore[arg-type]
        with self.assertRaises(StorageSerializationError):
            ObjectMetadata.from_dict({"key": self.key.key, "size": 1, "content_type": "text/plain", "etag": self.digest, "created_at": "2027-01-01T00:00:00Z", "storage_class": "COLD"})  # type: ignore[arg-type]
        with self.assertRaises(StorageSerializationError):
            ObjectMetadata.from_dict("not-a-mapping")  # type: ignore[arg-type]


class CustomMetadataTests(unittest.TestCase):
    def test_none_becomes_empty_mapping(self) -> None:
        frozen = freeze_metadata(None)
        self.assertEqual(dict(frozen), {})

    def test_valid_metadata_is_frozen_copy(self) -> None:
        source = {"owner": "alice", "trace": "abc"}
        frozen = freeze_metadata(source)
        self.assertEqual(dict(frozen), source)
        with self.assertRaises(TypeError):
            frozen["owner"] = "bob"  # type: ignore[index]

    def test_rejects_non_mapping(self) -> None:
        with self.assertRaises(StorageValidationError):
            freeze_metadata([("a", "b")])  # type: ignore[arg-type]

    def test_rejects_too_many_entries(self) -> None:
        with self.assertRaises(StorageValidationError):
            freeze_metadata({str(i): "v" for i in range(MAX_CUSTOM_METADATA_ENTRIES + 1)})

    def test_rejects_long_key(self) -> None:
        with self.assertRaises(StorageValidationError):
            freeze_metadata({"k" * (MAX_CUSTOM_METADATA_KEY_LENGTH + 1): "v"})

    def test_rejects_long_value(self) -> None:
        with self.assertRaises(StorageValidationError):
            freeze_metadata({"k": "v" * (MAX_CUSTOM_METADATA_VALUE_LENGTH + 1)})

    def test_rejects_non_string_value(self) -> None:
        with self.assertRaises(StorageValidationError):
            freeze_metadata({"k": 1})  # type: ignore[dict-item]

    def test_rejects_control_characters_in_key(self) -> None:
        with self.assertRaises(StorageValidationError):
            freeze_metadata({"a\nb": "v"})

    def test_rejects_control_characters_in_value(self) -> None:
        with self.assertRaises(StorageValidationError):
            freeze_metadata({"k": "bad\x00value"})
            freeze_metadata({"k": "bad\x7fvalue"})

    def test_rejects_oversized_total_bytes(self) -> None:
        entries = {
            f"key-{i}": "v" * 2000
            for i in range(MAX_CUSTOM_METADATA_BYTES // 2000 + 2)
        }
        with self.assertRaises(StorageValidationError):
            freeze_metadata(entries)


class UploadModelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.key = StorageKey.parse("tenants/acme/big.bin")
        self.now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        self.digest = sha256_hex(b"x")

    def test_upload_part_valid_and_roundtrip(self) -> None:
        part = UploadPart(size=10, sha256=self.digest)
        self.assertEqual(UploadPart.from_dict(part.to_dict()), part)
        self.assertEqual(part.to_dict(), {"size": 10, "sha256": self.digest})

    def test_upload_part_rejects_invalid(self) -> None:
        with self.assertRaises(StorageValidationError):
            UploadPart(size=-1, sha256=self.digest)
        with self.assertRaises(StorageValidationError):
            UploadPart(size=True, sha256=self.digest)  # type: ignore[arg-type]
        with self.assertRaises(StorageValidationError):
            UploadPart(size=1, sha256="bad")
        with self.assertRaises(StorageSerializationError):
            UploadPart.from_dict("bad")  # type: ignore[arg-type]
        with self.assertRaises(StorageValidationError):
            UploadPart.from_dict({"size": 1, "sha256": "bad"})

    def test_session_expected_part_count(self) -> None:
        session = UploadSession(
            id="up-1",
            key=self.key,
            total_size=MIN_PART_SIZE * 2 + 10,
            part_size=MIN_PART_SIZE,
            created_at=self.now,
        )
        self.assertEqual(session.expected_part_count, 3)
        self.assertEqual(session.next_part_number, 1)
        self.assertEqual(session.received_bytes, 0)
        self.assertFalse(session.is_complete)
        self.assertFalse(session.is_expired(self.now))

    def test_session_zero_size_has_no_parts(self) -> None:
        session = UploadSession(
            id="up-0", key=self.key, total_size=0, part_size=MIN_PART_SIZE
        )
        self.assertEqual(session.expected_part_count, 0)
        self.assertTrue(session.is_complete)
        self.assertEqual(session.next_part_number, 1)

    def test_session_part_size_validation(self) -> None:
        for part_size in (0, MIN_PART_SIZE - 1, MAX_PART_SIZE + 1, True, "x"):
            with self.subTest(part_size=part_size):
                with self.assertRaises(StorageValidationError):
                    UploadSession(
                        id="up", key=self.key, total_size=10, part_size=part_size  # type: ignore[arg-type]
                    )

    def test_session_total_size_validation(self) -> None:
        for total_size in (-1, True, "10"):
            with self.subTest(total_size=total_size):
                with self.assertRaises(StorageValidationError):
                    UploadSession(
                        id="up",
                        key=self.key,
                        total_size=total_size,  # type: ignore[arg-type]
                        part_size=MIN_PART_SIZE,
                    )

    def test_session_too_many_parts_rejected(self) -> None:
        with self.assertRaises(StorageValidationError) as ctx:
            UploadSession(
                id="up",
                key=self.key,
                total_size=MIN_PART_SIZE * (MAX_PARTS + 1),
                part_size=MIN_PART_SIZE,
            )
        self.assertIn("too many parts", str(ctx.exception))

    def test_session_identity_validation(self) -> None:
        for session_id in ("", "   ", "a\nb", "x" * 256, 5):
            with self.subTest(session_id=session_id):
                with self.assertRaises(StorageValidationError):
                    UploadSession(
                        id=session_id,  # type: ignore[arg-type]
                        key=self.key,
                        total_size=0,
                        part_size=MIN_PART_SIZE,
                    )
        with self.assertRaises(StorageValidationError):
            UploadSession(
                id="up", key="tenants/acme/x", total_size=0, part_size=MIN_PART_SIZE  # type: ignore[arg-type]
            )

    def test_session_expiry_validation(self) -> None:
        with self.assertRaises(StorageValidationError):
            UploadSession(
                id="up",
                key=self.key,
                total_size=0,
                part_size=MIN_PART_SIZE,
                created_at=self.now,
                expires_at=self.now,
            )
        expired = UploadSession(
            id="up",
            key=self.key,
            total_size=0,
            part_size=MIN_PART_SIZE,
            created_at=self.now,
            expires_at=self.now + timedelta(seconds=10),
        )
        self.assertTrue(expired.is_expired(self.now + timedelta(seconds=10)))
        self.assertTrue(expired.is_expired(self.now + timedelta(hours=1)))
        self.assertFalse(expired.is_expired(self.now + timedelta(seconds=9)))

    def test_session_parts_validation(self) -> None:
        with self.assertRaises(StorageValidationError):
            UploadSession(
                id="up",
                key=self.key,
                total_size=MIN_PART_SIZE,
                part_size=MIN_PART_SIZE,
                parts={0: UploadPart(1, self.digest)},
            )
        with self.assertRaises(StorageValidationError):
            UploadSession(
                id="up",
                key=self.key,
                total_size=MIN_PART_SIZE,
                part_size=MIN_PART_SIZE,
                parts={2: UploadPart(1, self.digest)},
            )
        with self.assertRaises(StorageValidationError):
            UploadSession(
                id="up",
                key=self.key,
                total_size=MIN_PART_SIZE,
                part_size=MIN_PART_SIZE,
                parts={"x": UploadPart(1, self.digest)},  # type: ignore[dict-item]
            )
        with self.assertRaises(StorageValidationError):
            UploadSession(
                id="up",
                key=self.key,
                total_size=MIN_PART_SIZE,
                part_size=MIN_PART_SIZE,
                parts={1: "bad"},  # type: ignore[dict-item]
            )

    def test_session_parts_tuple_and_mapping_coercion(self) -> None:
        session = UploadSession(
            id="up",
            key=self.key,
            total_size=MIN_PART_SIZE,
            part_size=MIN_PART_SIZE,
            parts={
                1: (MIN_PART_SIZE, self.digest),
            },
        )
        self.assertIsInstance(session.parts[1], UploadPart)
        self.assertEqual(session.next_part_number, 2)
        self.assertTrue(session.is_complete)
        self.assertEqual(session.received_bytes, MIN_PART_SIZE)

    def test_session_with_part_and_without_parts(self) -> None:
        session = UploadSession(
            id="up",
            key=self.key,
            total_size=MIN_PART_SIZE * 2,
            part_size=MIN_PART_SIZE,
            created_at=self.now,
        )
        updated = session.with_part(1, UploadPart(MIN_PART_SIZE, self.digest))
        self.assertEqual(updated.next_part_number, 2)
        self.assertNotIn(1, session.parts)
        cleared = updated.without_parts()
        self.assertEqual(dict(cleared.parts), {})

    def test_session_roundtrip(self) -> None:
        session = UploadSession(
            id="up-1",
            key=self.key,
            total_size=MIN_PART_SIZE * 2,
            part_size=MIN_PART_SIZE,
            created_at=self.now,
            expires_at=self.now + timedelta(hours=1),
            parts={
                1: UploadPart(MIN_PART_SIZE, self.digest),
                2: UploadPart(MIN_PART_SIZE, self.digest),
            },
        )
        restored = UploadSession.from_dict(session.to_dict())
        self.assertEqual(restored, session)
        self.assertIsInstance(restored.parts, MappingProxyType)

    def test_session_from_dict_rejects_bad_payloads(self) -> None:
        good = UploadSession(
            id="up", key=self.key, total_size=0, part_size=MIN_PART_SIZE
        ).to_dict()
        cases = [
            "bad",
            {**good, "parts": []},
            {**good, "parts": {"x": {"size": 1, "sha256": self.digest}}},
            {**good, "parts": {"1": "bad"}},
            {**good, "key": "bad"},
            {**good, "part_size": 1},
            {**good, "expires_at": "not-a-date"},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(StorageSerializationError):
                    UploadSession.from_dict(payload)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()

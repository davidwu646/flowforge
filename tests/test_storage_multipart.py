"""Tests for multipart uploads over memory and disk backends."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from flowforge.storage.backends import InMemoryBackend, LocalDiskBackend
from flowforge.storage.errors import (
    ChecksumMismatchError,
    InvalidUploadPartError,
    StorageObjectNotFoundError,
    StorageValidationError,
    UploadIncompleteError,
    UploadSessionExpiredError,
    UploadSessionNotFoundError,
)
from flowforge.storage.models import (
    INTERNAL_PATH_PREFIX,
    MAX_OBJECT_SIZE,
    MAX_PARTS,
    MAX_PART_SIZE,
    MIN_PART_SIZE,
    StorageKey,
    UploadPart,
    sha256_hex,
)
from flowforge.storage.multipart import (
    DEFAULT_SESSION_TTL_SECONDS,
    MAX_SESSION_TTL_SECONDS,
    MultipartManager,
)

T0 = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
PART = MIN_PART_SIZE
KEY = StorageKey.parse("tenants/acme/uploads/big.bin")


class MutableClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> None:
        self.value = self.value + timedelta(**kwargs)


class MultipartTestBase(unittest.TestCase):
    def make_backend(self) -> InMemoryBackend:
        return InMemoryBackend()

    def setUp(self) -> None:
        self.backend = self.make_backend()
        self.clock = MutableClock(T0)
        self.manager = MultipartManager(
            self.backend, clock=self.clock, id_factory=iter_ids()
        )

    def new_session(self, total_size: int | None = None, part_size: int = PART):
        size = PART * 2 + 10 if total_size is None else total_size
        return self.manager.initiate(
            KEY, total_size=size, part_size=part_size, content_type="application/octet-stream"
        )


def iter_ids():
    counter = {"n": 0}

    def next_id() -> str:
        counter["n"] += 1
        return f"session-{counter['n']}"

    return next_id


class MultipartInitiationTests(MultipartTestBase):
    def test_initiate_defaults(self) -> None:
        session = self.new_session()
        self.assertEqual(session.key, KEY)
        self.assertEqual(session.total_size, PART * 2 + 10)
        self.assertEqual(session.part_size, PART)
        self.assertEqual(session.expected_part_count, 3)
        self.assertEqual(session.created_at, T0)
        self.assertEqual(
            session.expires_at, T0 + timedelta(seconds=DEFAULT_SESSION_TTL_SECONDS)
        )
        self.assertEqual(dict(session.parts), {})

    def test_initiate_automatic_part_size(self) -> None:
        session = self.manager.initiate(KEY, total_size=100)
        self.assertEqual(session.part_size, MIN_PART_SIZE)
        session_big = self.manager.initiate(
            KEY, total_size=MAX_PART_SIZE * 2 + 5
        )
        self.assertEqual(session_big.part_size, MAX_PART_SIZE)
        self.assertEqual(session_big.expected_part_count, 3)

    def test_initiate_zero_total_size(self) -> None:
        session = self.manager.initiate(KEY, total_size=0)
        self.assertEqual(session.expected_part_count, 0)
        self.assertTrue(session.is_complete)

    def test_initiate_validates_key(self) -> None:
        with self.assertRaises(StorageValidationError):
            self.manager.initiate("tenants/acme/x", total_size=10)  # type: ignore[arg-type]

    def test_initiate_validates_total_size(self) -> None:
        for size in (-1, MAX_OBJECT_SIZE + 1, True, "10", 1.5):
            with self.subTest(size=size):
                with self.assertRaises(StorageValidationError):
                    self.manager.initiate(KEY, total_size=size)  # type: ignore[arg-type]

    def test_initiate_validates_part_size_bounds(self) -> None:
        for part_size in (MIN_PART_SIZE - 1, MAX_PART_SIZE + 1, 0, True, "x"):
            with self.subTest(part_size=part_size):
                with self.assertRaises(StorageValidationError):
                    self.manager.initiate(
                        KEY, total_size=PART * 2, part_size=part_size  # type: ignore[arg-type]
                    )

    def test_initiate_rejects_too_many_parts(self) -> None:
        with self.assertRaises(StorageValidationError):
            self.manager.initiate(
                KEY,
                total_size=MIN_PART_SIZE * (MAX_PARTS + 1),
                part_size=MIN_PART_SIZE,
            )

    def test_initiate_validates_ttl_and_content_type(self) -> None:
        with self.assertRaises(StorageValidationError):
            self.manager.initiate(KEY, total_size=10, session_ttl_seconds=0)
        with self.assertRaises(StorageValidationError):
            self.manager.initiate(
                KEY, total_size=10, session_ttl_seconds=MAX_SESSION_TTL_SECONDS + 1
            )
        with self.assertRaises(StorageValidationError):
            self.manager.initiate(
                KEY, total_size=10, session_ttl_seconds="60"  # type: ignore[arg-type]
            )
        with self.assertRaises(StorageValidationError):
            self.manager.initiate(KEY, total_size=10, content_type="bad")

    def test_initiate_rejects_duplicate_session_id(self) -> None:
        self.manager.initiate(KEY, total_size=10, session_id="fixed")
        with self.assertRaises(StorageValidationError):
            self.manager.initiate(KEY, total_size=10, session_id="fixed")

    def test_initiate_rejects_duplicate_persisted_session_id(self) -> None:
        self.manager.initiate(KEY, total_size=10, session_id="persisted")
        fresh = MultipartManager(self.backend, clock=self.clock)
        with self.assertRaises(StorageValidationError):
            fresh.initiate(KEY, total_size=10, session_id="persisted")

    def test_initiate_generated_ids_are_unique(self) -> None:
        manager = MultipartManager(self.backend, clock=self.clock)
        first = manager.initiate(KEY, total_size=10)
        second = manager.initiate(KEY, total_size=10)
        self.assertNotEqual(first.id, second.id)
        self.assertTrue(first.id.startswith("up_"))

    def test_manager_validates_constructor(self) -> None:
        with self.assertRaises(StorageValidationError):
            MultipartManager(self.backend, session_ttl_seconds=0)
        with self.assertRaises(StorageValidationError):
            MultipartManager(self.backend, session_ttl_seconds=True)  # type: ignore[arg-type]
        with self.assertRaises(StorageValidationError):
            MultipartManager(self.backend, id_factory=5)  # type: ignore[arg-type]
        with self.assertRaises(StorageValidationError):
            MultipartManager(self.backend, clock=object())

    def test_id_factory_must_return_nonempty_string(self) -> None:
        manager = MultipartManager(self.backend, clock=self.clock, id_factory=lambda: "")
        with self.assertRaises(StorageValidationError):
            manager.initiate(KEY, total_size=10)


class MultipartPartTests(MultipartTestBase):
    def test_upload_and_list_parts(self) -> None:
        session = self.new_session()
        first = self.manager.upload_part(session.id, 1, b"a" * PART)
        self.assertEqual(first.size, PART)
        self.assertEqual(first.sha256, sha256_hex(b"a" * PART))
        parts = self.manager.list_parts(session.id)
        self.assertEqual(list(parts), [1])
        self.assertIsInstance(parts[1], UploadPart)

    def test_upload_part_sha256_verified(self) -> None:
        session = self.new_session(total_size=PART)
        payload = b"z" * PART
        part = self.manager.upload_part(
            session.id, 1, payload, sha256=sha256_hex(payload)
        )
        self.assertEqual(part.size, PART)

    def test_upload_part_sha256_mismatch_raises(self) -> None:
        session = self.new_session(total_size=PART)
        with self.assertRaises(ChecksumMismatchError) as ctx:
            self.manager.upload_part(
                session.id, 1, b"z" * PART, sha256=sha256_hex(b"different")
            )
        self.assertEqual(ctx.exception.expected, sha256_hex(b"different"))
        self.assertEqual(ctx.exception.actual, sha256_hex(b"z" * PART))
        self.assertEqual(self.manager.list_parts(session.id), {})

    def test_upload_part_invalid_sha_format(self) -> None:
        session = self.new_session(total_size=PART)
        with self.assertRaises(StorageValidationError):
            self.manager.upload_part(session.id, 1, b"x" * PART, sha256="bad")

    def test_upload_part_part_number_bounds(self) -> None:
        session = self.new_session()  # 3 parts
        for number in (0, -1, 4, 100):
            with self.subTest(number=number):
                with self.assertRaises(InvalidUploadPartError) as ctx:
                    self.manager.upload_part(session.id, number, b"x" * PART)
                self.assertEqual(ctx.exception.part_number, number)
                self.assertEqual(ctx.exception.reason, "part_number_out_of_bounds")

    def test_upload_part_non_integer_part_number(self) -> None:
        session = self.new_session()
        for number in (True, "1", 1.0):
            with self.subTest(number=number):
                with self.assertRaises(StorageValidationError):
                    self.manager.upload_part(session.id, number, b"x")  # type: ignore[arg-type]

    def test_upload_part_non_bytes_data(self) -> None:
        session = self.new_session()
        with self.assertRaises(StorageValidationError):
            self.manager.upload_part(session.id, 1, "text")  # type: ignore[arg-type]

    def test_upload_part_size_rules_for_non_last(self) -> None:
        session = self.new_session()  # 3 parts: PART, PART, 10
        for bad in (b"", b"x" * (PART - 1), b"x" * (PART + 1)):
            with self.subTest(size=len(bad)):
                with self.assertRaises(InvalidUploadPartError) as ctx:
                    self.manager.upload_part(session.id, 1, bad)
                self.assertEqual(ctx.exception.reason, "size_mismatch")

    def test_upload_part_size_rules_for_last(self) -> None:
        session = self.new_session()  # last part 10 bytes
        with self.assertRaises(InvalidUploadPartError) as ctx:
            self.manager.upload_part(session.id, 3, b"x" * PART)
        self.assertEqual(ctx.exception.reason, "size_mismatch")
        part = self.manager.upload_part(session.id, 3, b"y" * 10)
        self.assertEqual(part.size, 10)

    def test_upload_part_exact_multiple_last_part(self) -> None:
        session = self.new_session(total_size=PART * 2)
        self.assertEqual(session.expected_part_count, 2)
        self.manager.upload_part(session.id, 1, b"a" * PART)
        part = self.manager.upload_part(session.id, 2, b"b" * PART)
        self.assertEqual(part.size, PART)

    def test_upload_part_out_of_order_and_overwrite(self) -> None:
        session = self.new_session(total_size=PART * 2)
        self.manager.upload_part(session.id, 2, b"b" * PART)
        self.manager.upload_part(session.id, 1, b"a" * PART)
        replacement = self.manager.upload_part(session.id, 1, b"c" * PART)
        self.assertEqual(replacement.sha256, sha256_hex(b"c" * PART))
        self.assertEqual(self.manager.list_parts(session.id)[1], replacement)

    def test_upload_part_persisted_under_internal_prefix(self) -> None:
        session = self.new_session(total_size=PART)
        self.manager.upload_part(session.id, 1, b"p" * PART)
        keys = [
            item.key.key
            for item in self.backend.list(
                tenant="_internal", prefix=f"tenants/_internal/{INTERNAL_PATH_PREFIX}/"
            )
        ]
        self.assertTrue(any(f"/{session.id}/parts/00001" in key for key in keys))
        self.assertTrue(any(key.endswith("/session.json") for key in keys))
        # user object itself must not exist until completion
        self.assertFalse(self.backend.exists(KEY))

    def test_upload_part_unknown_session(self) -> None:
        with self.assertRaises(UploadSessionNotFoundError):
            self.manager.upload_part("missing", 1, b"x")

    def test_upload_part_invalid_session_id(self) -> None:
        for session_id in ("", 5, None):
            with self.subTest(session_id=session_id):
                with self.assertRaises(StorageValidationError):
                    self.manager.upload_part(session_id, 1, b"x")  # type: ignore[arg-type]

    def test_upload_part_after_expiry(self) -> None:
        session = self.manager.initiate(
            KEY, total_size=PART, session_ttl_seconds=10
        )
        self.clock.advance(seconds=10)
        with self.assertRaises(UploadSessionExpiredError) as ctx:
            self.manager.upload_part(session.id, 1, b"x" * PART)
        self.assertEqual(ctx.exception.session_id, session.id)

    def test_upload_part_before_expiry_boundary(self) -> None:
        session = self.manager.initiate(
            KEY, total_size=PART, session_ttl_seconds=10
        )
        self.clock.advance(seconds=9)
        self.manager.upload_part(session.id, 1, b"x" * PART)

    def test_upload_part_recovers_session_from_backend(self) -> None:
        session = self.new_session(total_size=PART)
        fresh = MultipartManager(self.backend, clock=self.clock)
        fresh.upload_part(session.id, 1, b"q" * PART)
        self.assertEqual(fresh.list_parts(session.id)[1].size, PART)

    def test_correct_part_alias(self) -> None:
        session = self.new_session(total_size=PART)
        self.manager.upload_part(session.id, 1, b"a" * PART)
        corrected = self.manager.correct_part(session.id, 1, b"b" * PART)
        self.assertEqual(corrected.sha256, sha256_hex(b"b" * PART))


class MultipartCompletionTests(MultipartTestBase):
    def upload_all(self, session_id: str, total: int, part_size: int = PART) -> bytes:
        chunks = []
        remaining = total
        number = 1
        while remaining > 0:
            size = min(part_size, remaining)
            chunk = bytes([number % 256]) * size
            self.manager.upload_part(session_id, number, chunk)
            chunks.append(chunk)
            remaining -= size
            number += 1
        return b"".join(chunks)

    def test_complete_happy_path(self) -> None:
        session = self.new_session(total_size=PART * 2 + 10)
        assembled = self.upload_all(session.id, session.total_size)
        metadata = self.manager.complete(session.id, sha256=sha256_hex(assembled))
        self.assertEqual(metadata.size, len(assembled))
        self.assertEqual(metadata.etag, sha256_hex(assembled))
        self.assertEqual(metadata.content_type, "application/octet-stream")
        self.assertEqual(self.backend.get(KEY), assembled)

    def test_complete_custom_content_type(self) -> None:
        session = self.new_session(total_size=10)
        self.manager.upload_part(session.id, 1, b"0123456789")
        metadata = self.manager.complete(session.id, content_type="text/plain")
        self.assertEqual(metadata.content_type, "text/plain")

    def test_complete_zero_byte_upload(self) -> None:
        session = self.new_session(total_size=0)
        metadata = self.manager.complete(session.id, sha256=sha256_hex(b""))
        self.assertEqual(metadata.size, 0)
        self.assertEqual(self.backend.get(KEY), b"")

    def test_complete_cleans_up_parts_and_session(self) -> None:
        session = self.new_session(total_size=PART + 5)
        self.upload_all(session.id, session.total_size)
        self.manager.complete(session.id)
        internal = self.backend.list(tenant="_internal")
        self.assertEqual(internal, [])
        with self.assertRaises(UploadSessionNotFoundError):
            self.manager.list_parts(session.id)
        with self.assertRaises(UploadSessionNotFoundError):
            self.manager.complete(session.id)

    def test_complete_missing_parts(self) -> None:
        session = self.new_session()  # 3 parts
        self.manager.upload_part(session.id, 2, b"m" * PART)
        with self.assertRaises(UploadIncompleteError) as ctx:
            self.manager.complete(session.id)
        self.assertEqual(ctx.exception.reason, "missing_parts")
        self.assertEqual(ctx.exception.missing_parts, (1, 3))

    def test_complete_overall_sha256_mismatch(self) -> None:
        session = self.new_session(total_size=PART)
        payload = self.upload_all(session.id, PART)
        with self.assertRaises(ChecksumMismatchError) as ctx:
            self.manager.complete(session.id, sha256=sha256_hex(payload + b"x"))
        self.assertEqual(ctx.exception.key, KEY.key)
        # parts remain so caller can retry
        self.assertEqual(len(self.manager.list_parts(session.id)), 1)
        self.manager.complete(session.id)

    def test_complete_invalid_sha256_format(self) -> None:
        session = self.new_session(total_size=0)
        with self.assertRaises(StorageValidationError):
            self.manager.complete(session.id, sha256="bad")

    def test_complete_detects_tampered_part_payload(self) -> None:
        session = self.new_session(total_size=PART)
        self.manager.upload_part(session.id, 1, b"a" * PART)
        part_key = StorageKey.parse(
            f"tenants/_internal/{INTERNAL_PATH_PREFIX}/{session.id}/parts/00001"
        )
        self.backend.put(part_key, b"b" * PART)
        with self.assertRaises(ChecksumMismatchError):
            self.manager.complete(session.id)
        self.assertFalse(self.backend.exists(KEY))

    def test_complete_detects_missing_part_payload(self) -> None:
        session = self.new_session(total_size=PART)
        self.manager.upload_part(session.id, 1, b"a" * PART)
        part_key = StorageKey.parse(
            f"tenants/_internal/{INTERNAL_PATH_PREFIX}/{session.id}/parts/00001"
        )
        self.backend.delete(part_key)
        with self.assertRaises(UploadIncompleteError) as ctx:
            self.manager.complete(session.id)
        self.assertEqual(ctx.exception.reason, "part_payload_missing")

    def test_complete_unknown_session(self) -> None:
        with self.assertRaises(UploadSessionNotFoundError):
            self.manager.complete("nope")

    def test_complete_expired_session(self) -> None:
        session = self.manager.initiate(
            KEY, total_size=PART, session_ttl_seconds=5
        )
        self.upload_all(session.id, PART)
        self.clock.advance(seconds=6)
        with self.assertRaises(UploadSessionExpiredError):
            self.manager.complete(session.id)

    def test_complete_preserves_part_order(self) -> None:
        session = self.new_session(total_size=PART * 2)
        first = b"1" * PART
        second = b"2" * PART
        self.manager.upload_part(session.id, 2, second)
        self.manager.upload_part(session.id, 1, first)
        self.manager.complete(session.id)
        self.assertEqual(self.backend.get(KEY), first + second)


class MultipartAbortAndExpiryTests(MultipartTestBase):
    def test_abort_removes_parts_and_session(self) -> None:
        session = self.new_session(total_size=PART + 1)
        self.manager.upload_part(session.id, 1, b"a" * PART)
        self.assertTrue(self.manager.abort(session.id))
        self.assertEqual(self.backend.list(tenant="_internal"), [])
        self.assertFalse(self.backend.exists(KEY))
        with self.assertRaises(UploadSessionNotFoundError):
            self.manager.abort(session.id)

    def test_abort_unknown_session(self) -> None:
        with self.assertRaises(UploadSessionNotFoundError):
            self.manager.abort("missing")

    def test_expire_stale_sweeps_expired_sessions_only(self) -> None:
        short = self.manager.initiate(KEY, total_size=PART, session_ttl_seconds=10)
        long = self.manager.initiate(KEY, total_size=PART, session_ttl_seconds=100)
        self.manager.upload_part(short.id, 1, b"a" * PART)
        self.manager.upload_part(long.id, 1, b"b" * PART)
        self.clock.advance(seconds=10)
        expired = self.manager.expire_stale()
        self.assertEqual(expired, [short.id])
        self.assertFalse(self.backend.exists(
            StorageKey.parse(
                f"tenants/_internal/{INTERNAL_PATH_PREFIX}/{short.id}/parts/00001"
            )
        ))
        self.assertEqual(len(self.manager.list_parts(long.id)), 1)
        with self.assertRaises(UploadSessionNotFoundError):
            self.manager.list_parts(short.id)

    def test_expire_stale_with_explicit_now(self) -> None:
        session = self.manager.initiate(KEY, total_size=PART, session_ttl_seconds=10)
        self.assertEqual(self.manager.expire_stale(now=T0 + timedelta(seconds=5)), [])
        self.assertEqual(
            self.manager.expire_stale(now=T0 + timedelta(seconds=11)), [session.id]
        )

    def test_expire_stale_discovers_persisted_sessions(self) -> None:
        session = self.manager.initiate(KEY, total_size=PART, session_ttl_seconds=10)
        self.manager.upload_part(session.id, 1, b"a" * PART)
        fresh = MultipartManager(self.backend, clock=self.clock)
        expired = fresh.expire_stale(now=T0 + timedelta(seconds=20))
        self.assertEqual(expired, [session.id])
        self.assertEqual(self.backend.list(tenant="_internal"), [])

    def test_expire_stale_ignores_non_session_internal_files(self) -> None:
        self.backend.put(
            StorageKey.parse(
                f"tenants/_internal/{INTERNAL_PATH_PREFIX}/other/marker.txt"
            ),
            b"x",
        )
        self.assertEqual(self.manager.expire_stale(now=T0 + timedelta(days=2)), [])
        self.assertEqual(len(self.backend.list(tenant="_internal")), 1)

    def test_sessions_survive_manager_restart(self) -> None:
        session = self.new_session(total_size=PART)
        self.manager.upload_part(session.id, 1, b"a" * PART)
        fresh = MultipartManager(self.backend, clock=self.clock)
        metadata = fresh.complete(session.id)
        self.assertEqual(metadata.size, PART)
        self.assertEqual(self.backend.get(KEY), b"a" * PART)


class DiskMultipartTests(MultipartTestBase):
    def make_backend(self) -> LocalDiskBackend:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        return LocalDiskBackend(self._tmp.name)

    def test_disk_multipart_happy_path(self) -> None:
        session = self.new_session(total_size=PART * 2 + 3)
        chunks = [b"a" * PART, b"b" * PART, b"ccc"]
        for number, chunk in enumerate(chunks, start=1):
            self.manager.upload_part(
                session.id, number, chunk, sha256=sha256_hex(chunk)
            )
        metadata = self.manager.complete(
            session.id, sha256=sha256_hex(b"".join(chunks))
        )
        self.assertEqual(metadata.size, PART * 2 + 3)
        self.assertEqual(self.backend.get(KEY), b"".join(chunks))
        self.assertEqual(self.backend.list(tenant="_internal"), [])

    def test_disk_multipart_abort_cleans_files(self) -> None:
        session = self.new_session(total_size=PART)
        self.manager.upload_part(session.id, 1, b"a" * PART)
        self.manager.abort(session.id)
        self.assertEqual(self.backend.list(tenant="_internal"), [])
        self.assertFalse(self.backend.exists(KEY))


if __name__ == "__main__":
    unittest.main()

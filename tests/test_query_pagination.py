"""Tests for FlowForge offset, cursor, keyset pagination, and QueryEngine."""

from __future__ import annotations

import base64
import json
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

from flowforge.query import (
    CursorCodec,
    CursorDirection,
    CursorExpiredError,
    CursorMismatchError,
    CursorPayload,
    CursorTamperError,
    CursorValidationError,
    DEFAULT_MAX_PAGE_SIZE,
    Page,
    PaginationValidationError,
    QueryEngine,
    QueryError,
    keyset_paginate,
    offset_paginate,
)


SECRET = "unit-test-secret-0123456789abcdef"
SCHEMA = {
    "id": "int",
    "status": {"type": "enum", "values": ["running", "succeeded", "failed"]},
    "amount": "float",
    "name": "str",
    "rank": "int",
    "created": "date",
}


def rows(count: int = 7) -> list[dict[str, Any]]:
    return [
        {
            "id": index,
            "status": "running" if index % 2 else "succeeded",
            "amount": float(index * 10),
            "name": f"item-{index}",
            "rank": (index + 1) // 2,
            "created": f"2026-01-{index:02d}",
        }
        for index in range(1, count + 1)
    ]


class OffsetPaginationTests(unittest.TestCase):
    def test_first_page_metadata(self) -> None:
        page = offset_paginate(rows(7), page=1, page_size=3)
        self.assertIsInstance(page, Page)
        self.assertEqual([item["id"] for item in page.items], [1, 2, 3])
        self.assertEqual(page.total, 7)
        self.assertEqual(page.page, 1)
        self.assertEqual(page.page_size, 3)
        self.assertEqual(page.pages, 3)
        self.assertTrue(page.has_next)
        self.assertFalse(page.has_previous)
        self.assertEqual(page.offset, 0)
        self.assertIsNone(page.next_cursor)
        self.assertIsNone(page.previous_cursor)

    def test_middle_page_metadata(self) -> None:
        page = offset_paginate(rows(7), page=2, page_size=3)
        self.assertEqual([item["id"] for item in page.items], [4, 5, 6])
        self.assertTrue(page.has_next)
        self.assertTrue(page.has_previous)
        self.assertEqual(page.offset, 3)

    def test_last_page_metadata(self) -> None:
        page = offset_paginate(rows(7), page=3, page_size=3)
        self.assertEqual([item["id"] for item in page.items], [7])
        self.assertFalse(page.has_next)
        self.assertTrue(page.has_previous)
        self.assertEqual(page.pages, 3)

    def test_exact_multiple_has_no_extra_page(self) -> None:
        page = offset_paginate(rows(6), page=2, page_size=3)
        self.assertEqual(page.pages, 2)
        self.assertFalse(page.has_next)

    def test_page_beyond_end_is_empty(self) -> None:
        page = offset_paginate(rows(7), page=9, page_size=3)
        self.assertEqual(page.items, ())
        self.assertEqual(page.pages, 3)
        self.assertFalse(page.has_next)
        self.assertTrue(page.has_previous)
        self.assertEqual(page.offset, 24)

    def test_empty_sequence(self) -> None:
        page = offset_paginate([], page=1, page_size=10)
        self.assertEqual(page.items, ())
        self.assertEqual(page.total, 0)
        self.assertEqual(page.pages, 0)
        self.assertFalse(page.has_next)
        self.assertFalse(page.has_previous)

    def test_empty_sequence_beyond_first_page(self) -> None:
        page = offset_paginate([], page=2, page_size=10)
        self.assertEqual(page.pages, 0)
        self.assertFalse(page.has_previous)

    def test_default_page_and_size(self) -> None:
        page = offset_paginate(rows(30))
        self.assertEqual(page.page, 1)
        self.assertEqual(page.page_size, 25)
        self.assertEqual(len(page.items), 25)
        self.assertTrue(page.has_next)

    def test_page_size_cap(self) -> None:
        page = offset_paginate(rows(7), page_size=500)
        self.assertEqual(page.page_size, DEFAULT_MAX_PAGE_SIZE)

    def test_invalid_page_values(self) -> None:
        for page in (0, -1, True, 1.5, "1"):
            with self.subTest(page=page):
                with self.assertRaises(PaginationValidationError):
                    offset_paginate(rows(), page=page)  # type: ignore[arg-type]

    def test_invalid_page_size_values(self) -> None:
        for size in (0, -1, True, 2.5, "2"):
            with self.subTest(size=size):
                with self.assertRaises(PaginationValidationError):
                    offset_paginate(rows(), page_size=size)  # type: ignore[arg-type]

    def test_invalid_max_page_size(self) -> None:
        with self.assertRaises(PaginationValidationError):
            offset_paginate(rows(), max_page_size=0)

    def test_page_is_immutable(self) -> None:
        page = offset_paginate(rows(2), page_size=2)
        with self.assertRaises(AttributeError):
            page.total = 99  # type: ignore[misc]


class CursorCodecTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        self.codec = CursorCodec(
            SECRET,
            ttl_seconds=60,
            clock=lambda: self.now,
        )

    def payload(self, **overrides: Any) -> CursorPayload:
        base: dict[str, Any] = {
            "sort_values": (3, "abc"),
            "item_id": 42,
            "direction": CursorDirection.FORWARD,
            "filter_fingerprint": "f" * 64,
            "sort_fingerprint": "a" * 64,
        }
        base.update(overrides)
        return CursorPayload(**base)

    def test_round_trip_forward(self) -> None:
        token = self.codec.encode(self.payload())
        decoded = self.codec.decode(token)
        self.assertEqual(decoded.sort_values, (3, "abc"))
        self.assertEqual(decoded.item_id, 42)
        self.assertEqual(decoded.direction, CursorDirection.FORWARD)
        self.assertEqual(decoded.filter_fingerprint, "f" * 64)
        self.assertEqual(decoded.sort_fingerprint, "a" * 64)
        self.assertEqual(decoded.issued_at, self.now)
        self.assertEqual(decoded.expires_at, self.now + timedelta(seconds=60))

    def test_round_trip_backward(self) -> None:
        token = self.codec.encode(self.payload(direction=CursorDirection.BACKWARD))
        self.assertEqual(
            self.codec.decode(token).direction,
            CursorDirection.BACKWARD,
        )

    def test_round_trip_null_date_and_datetime_values(self) -> None:
        payload = self.payload(
            sort_values=(None, "2026-01-02", "2026-01-02T03:04:05Z"),
        )
        decoded = self.codec.decode(self.codec.encode(payload))
        self.assertEqual(decoded.sort_values, (None, "2026-01-02", "2026-01-02T03:04:05Z"))

    def test_tokens_are_opaque_and_deterministic(self) -> None:
        first = self.codec.encode(self.payload())
        second = self.codec.encode(self.payload())
        self.assertEqual(first, second)
        self.assertNotIn("abc", first)
        self.assertNotIn("42", first)
        self.assertEqual(first.count("."), 1)

    def test_token_body_is_canonical_json(self) -> None:
        token = self.codec.encode(self.payload())
        body = token.split(".", 1)[0]
        decoded = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        self.assertEqual(decoded["i"], 42)
        self.assertEqual(decoded["d"], "forward")
        self.assertEqual(decoded["f"], "f" * 64)
        self.assertEqual(decoded["v"], 1)

    def test_tampered_body_detected(self) -> None:
        token = self.codec.encode(self.payload())
        body, signature = token.split(".")
        replacement = "A" if body[4] != "A" else "B"
        tampered = f"{body[:4]}{replacement}{body[5:]}.{signature}"
        with self.assertRaises(CursorTamperError):
            self.codec.decode(tampered)

    def test_tampered_signature_detected(self) -> None:
        token = self.codec.encode(self.payload())
        body, signature = token.split(".")
        replacement = "A" if signature[0] != "A" else "B"
        with self.assertRaises(CursorTamperError):
            self.codec.decode(f"{body}.{replacement}{signature[1:]}")

    def test_wrong_secret_detected(self) -> None:
        token = self.codec.encode(self.payload())
        other = CursorCodec("another-secret-0123456789abcdef", clock=lambda: self.now)
        with self.assertRaises(CursorTamperError):
            other.decode(token)

    def test_expired_cursor_detected(self) -> None:
        token = self.codec.encode(self.payload())
        self.now = self.now + timedelta(seconds=61)
        with self.assertRaises(CursorExpiredError):
            self.codec.decode(token)

    def test_cursor_is_valid_before_expiry(self) -> None:
        token = self.codec.encode(self.payload())
        self.now = self.now + timedelta(seconds=59)
        self.assertEqual(self.codec.decode(token).item_id, 42)

    def test_exact_expiry_instant_is_expired(self) -> None:
        token = self.codec.encode(self.payload())
        self.now = self.now + timedelta(seconds=60)
        with self.assertRaises(CursorExpiredError):
            self.codec.decode(token)

    def test_filter_mismatch_detected(self) -> None:
        token = self.codec.encode(self.payload())
        with self.assertRaises(CursorMismatchError):
            self.codec.decode(token, expected_filter_fingerprint="e" * 64)

    def test_sort_mismatch_detected(self) -> None:
        token = self.codec.encode(self.payload())
        with self.assertRaises(CursorMismatchError):
            self.codec.decode(token, expected_sort_fingerprint="b" * 64)

    def test_direction_mismatch_detected(self) -> None:
        token = self.codec.encode(self.payload(direction=CursorDirection.FORWARD))
        with self.assertRaises(CursorMismatchError):
            self.codec.decode(token, expected_direction=CursorDirection.BACKWARD)

    def test_malformed_tokens_rejected(self) -> None:
        for token in ("", "abc", "a.b.c", ".abc", "abc.", "a b.c", "!!!!.!!!!"):
            with self.subTest(token=token):
                with self.assertRaises(CursorValidationError):
                    self.codec.decode(token)

    def test_oversized_token_rejected(self) -> None:
        codec = CursorCodec(SECRET, max_length=64, clock=lambda: self.now)
        with self.assertRaises(CursorValidationError):
            codec.decode("a" * 65)

    def test_payload_validation(self) -> None:
        with self.assertRaises(CursorValidationError):
            self.payload(sort_values=("a", object()))
        with self.assertRaises(CursorValidationError):
            self.payload(item_id={"nested": 1})
        with self.assertRaises(CursorValidationError):
            self.payload(direction="forward")  # type: ignore[arg-type]
        with self.assertRaises(CursorValidationError):
            self.payload(filter_fingerprint="short")
        with self.assertRaises(CursorValidationError):
            self.payload(sort_fingerprint="short")
        with self.assertRaises(CursorValidationError):
            self.payload(sort_values=("x" * 5000,))

    def test_codec_configuration_validation(self) -> None:
        for secret in ("", "short", b"short", None):
            with self.subTest(secret=secret):
                with self.assertRaises(CursorValidationError):
                    CursorCodec(secret)  # type: ignore[arg-type]
        with self.assertRaises(CursorValidationError):
            CursorCodec(SECRET, ttl_seconds=0)
        with self.assertRaises(CursorValidationError):
            CursorCodec(SECRET, ttl_seconds=10_000_000)
        with self.assertRaises(CursorValidationError):
            CursorCodec(SECRET, max_length=10)
        with self.assertRaises(CursorValidationError):
            CursorCodec(SECRET, clock=123)  # type: ignore[arg-type]

    def test_naive_clock_rejected(self) -> None:
        codec = CursorCodec(SECRET, clock=lambda: datetime(2026, 1, 1))
        with self.assertRaises(CursorValidationError):
            codec.encode(self.payload())

    def test_error_hierarchy(self) -> None:
        for error in (
            CursorTamperError,
            CursorExpiredError,
            CursorMismatchError,
            CursorValidationError,
            PaginationValidationError,
        ):
            self.assertTrue(issubclass(error, QueryError))


class KeysetPaginationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.codec = CursorCodec(SECRET, ttl_seconds=300)
        self.data = rows(7)
        self.sort = "+id"

    def test_forward_pages_cover_all_items(self) -> None:
        seen: list[int] = []
        cursor = None
        pages = 0
        while True:
            page = keyset_paginate(
                self.data,
                self.sort,
                page_size=3,
                cursor=cursor,
                codec=self.codec,
                schema=SCHEMA,
            )
            seen.extend(int(item["id"]) for item in page.items)
            pages += 1
            if not page.has_next:
                break
            cursor = page.next_cursor
        self.assertEqual(seen, [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(pages, 3)

    def test_forward_page_metadata(self) -> None:
        page = keyset_paginate(
            self.data,
            self.sort,
            page_size=3,
            codec=self.codec,
            schema=SCHEMA,
        )
        self.assertEqual(page.total, 7)
        self.assertIsNone(page.page)
        self.assertIsNone(page.offset)
        self.assertTrue(page.has_next)
        self.assertFalse(page.has_previous)
        self.assertIsNotNone(page.next_cursor)
        self.assertIsNone(page.previous_cursor)

    def test_previous_cursor_round_trip(self) -> None:
        first = keyset_paginate(
            self.data,
            self.sort,
            page_size=3,
            codec=self.codec,
            schema=SCHEMA,
        )
        second = keyset_paginate(
            self.data,
            self.sort,
            page_size=3,
            cursor=first.next_cursor,
            codec=self.codec,
            schema=SCHEMA,
        )
        back = keyset_paginate(
            self.data,
            self.sort,
            page_size=3,
            cursor=second.previous_cursor,
            codec=self.codec,
            schema=SCHEMA,
        )
        self.assertEqual([item["id"] for item in back.items], [1, 2, 3])
        self.assertFalse(back.has_previous)
        self.assertTrue(back.has_next)

    def test_walk_forward_then_all_the_way_back(self) -> None:
        pages: list[Page] = []
        page = keyset_paginate(
            self.data,
            self.sort,
            page_size=3,
            codec=self.codec,
            schema=SCHEMA,
        )
        pages.append(page)
        while page.has_next:
            page = keyset_paginate(
                self.data,
                self.sort,
                page_size=3,
                cursor=page.next_cursor,
                codec=self.codec,
                schema=SCHEMA,
            )
            pages.append(page)
        self.assertEqual([len(item.items) for item in pages], [3, 3, 1])
        backwards: list[int] = []
        cursor = pages[-1].previous_cursor
        while cursor is not None:
            page = keyset_paginate(
                self.data,
                self.sort,
                page_size=3,
                cursor=cursor,
                codec=self.codec,
                schema=SCHEMA,
            )
            backwards.append([int(item["id"]) for item in page.items][0])
            cursor = page.previous_cursor
        self.assertEqual(backwards, [4, 1])

    def test_duplicate_sort_keys_forward(self) -> None:
        data = [
            {"id": index, "rank": rank}
            for index, rank in enumerate([1, 1, 2, 2, 2, 3, 3], start=1)
        ]
        seen: list[int] = []
        cursor = None
        while True:
            page = keyset_paginate(
                data,
                "+rank",
                page_size=2,
                cursor=cursor,
                codec=self.codec,
                schema=SCHEMA,
            )
            seen.extend(int(item["id"]) for item in page.items)
            if not page.has_next:
                break
            cursor = page.next_cursor
        self.assertEqual(seen, [1, 2, 3, 4, 5, 6, 7])

    def test_duplicate_sort_keys_backward(self) -> None:
        data = [
            {"id": index, "rank": rank}
            for index, rank in enumerate([1, 1, 2, 2, 2, 3, 3], start=1)
        ]
        page1 = keyset_paginate(
            data,
            "+rank",
            page_size=2,
            codec=self.codec,
            schema=SCHEMA,
        )
        page2 = keyset_paginate(
            data,
            "+rank",
            page_size=2,
            cursor=page1.next_cursor,
            codec=self.codec,
            schema=SCHEMA,
        )
        page3 = keyset_paginate(
            data,
            "+rank",
            page_size=2,
            cursor=page2.next_cursor,
            codec=self.codec,
            schema=SCHEMA,
        )
        self.assertEqual([item["id"] for item in page1.items], [1, 2])
        self.assertEqual([item["id"] for item in page2.items], [3, 4])
        self.assertEqual([item["id"] for item in page3.items], [5, 6])
        back = keyset_paginate(
            data,
            "+rank",
            page_size=2,
            cursor=page3.previous_cursor,
            codec=self.codec,
            schema=SCHEMA,
        )
        self.assertEqual([item["id"] for item in back.items], [3, 4])
        back_again = keyset_paginate(
            data,
            "+rank",
            page_size=2,
            cursor=back.previous_cursor,
            codec=self.codec,
            schema=SCHEMA,
        )
        self.assertEqual([item["id"] for item in back_again.items], [1, 2])

    def test_descending_navigation(self) -> None:
        page1 = keyset_paginate(
            self.data,
            "-id",
            page_size=3,
            codec=self.codec,
            schema=SCHEMA,
        )
        page2 = keyset_paginate(
            self.data,
            "-id",
            page_size=3,
            cursor=page1.next_cursor,
            codec=self.codec,
            schema=SCHEMA,
        )
        self.assertEqual([item["id"] for item in page1.items], [7, 6, 5])
        self.assertEqual([item["id"] for item in page2.items], [4, 3, 2])
        back = keyset_paginate(
            self.data,
            "-id",
            page_size=3,
            cursor=page2.previous_cursor,
            codec=self.codec,
            schema=SCHEMA,
        )
        self.assertEqual([item["id"] for item in back.items], [7, 6, 5])

    def test_multi_key_keyset(self) -> None:
        data = [
            {"id": 1, "rank": 1, "name": "b"},
            {"id": 2, "rank": 1, "name": "a"},
            {"id": 3, "rank": 2, "name": "a"},
            {"id": 4, "rank": 2, "name": "b"},
        ]
        page1 = keyset_paginate(
            data,
            "+rank,+name",
            page_size=2,
            codec=self.codec,
            schema=SCHEMA,
        )
        self.assertEqual([item["id"] for item in page1.items], [2, 1])
        page2 = keyset_paginate(
            data,
            "+rank,+name",
            page_size=2,
            cursor=page1.next_cursor,
            codec=self.codec,
            schema=SCHEMA,
        )
        self.assertEqual([item["id"] for item in page2.items], [3, 4])

    def test_keyset_null_ordering(self) -> None:
        data = [
            {"id": 1, "rank": None},
            {"id": 2, "rank": 2},
            {"id": 3, "rank": None},
            {"id": 4, "rank": 1},
        ]
        page1 = keyset_paginate(
            data,
            "+rank",
            page_size=2,
            codec=self.codec,
            schema=SCHEMA,
        )
        page2 = keyset_paginate(
            data,
            "+rank",
            page_size=2,
            cursor=page1.next_cursor,
            codec=self.codec,
            schema=SCHEMA,
        )
        self.assertEqual([item["id"] for item in page1.items], [4, 2])
        self.assertEqual([item["id"] for item in page2.items], [1, 3])

    def test_keyset_case_insensitive(self) -> None:
        data = [
            {"id": 1, "name": "beta"},
            {"id": 2, "name": "Alpha"},
            {"id": 3, "name": "beta"},
            {"id": 4, "name": "alpha"},
        ]
        page1 = keyset_paginate(
            data,
            "+name",
            page_size=2,
            codec=self.codec,
            schema=SCHEMA,
            case_insensitive=True,
        )
        page2 = keyset_paginate(
            data,
            "+name",
            page_size=2,
            cursor=page1.next_cursor,
            codec=self.codec,
            schema=SCHEMA,
            case_insensitive=True,
        )
        self.assertEqual([item["id"] for item in page1.items], [2, 4])
        self.assertEqual([item["id"] for item in page2.items], [1, 3])

    def test_keyset_natural_sort(self) -> None:
        data = [
            {"id": 1, "name": "item10"},
            {"id": 2, "name": "item2"},
            {"id": 3, "name": "item1"},
        ]
        page1 = keyset_paginate(
            data,
            "+name",
            page_size=2,
            codec=self.codec,
            schema=SCHEMA,
            natural=True,
        )
        page2 = keyset_paginate(
            data,
            "+name",
            page_size=2,
            cursor=page1.next_cursor,
            codec=self.codec,
            schema=SCHEMA,
            natural=True,
        )
        self.assertEqual([item["id"] for item in page1.items], [3, 2])
        self.assertEqual([item["id"] for item in page2.items], [1])

    def test_keyset_empty_sequence(self) -> None:
        page = keyset_paginate(
            [],
            "+id",
            page_size=10,
            codec=self.codec,
            schema=SCHEMA,
        )
        self.assertEqual(page.items, ())
        self.assertEqual(page.total, 0)
        self.assertFalse(page.has_next)
        self.assertFalse(page.has_previous)
        self.assertIsNone(page.next_cursor)

    def test_forward_beyond_last_returns_empty_and_previous_cursor(self) -> None:
        page = keyset_paginate(
            self.data,
            self.sort,
            page_size=10,
            codec=self.codec,
            schema=SCHEMA,
        )
        beyond = keyset_paginate(
            self.data,
            self.sort,
            page_size=3,
            cursor=page.next_cursor,
            codec=self.codec,
            schema=SCHEMA,
        )
        self.assertEqual(beyond.items, ())
        self.assertFalse(beyond.has_next)
        self.assertTrue(beyond.has_previous)
        self.assertIsNotNone(beyond.previous_cursor)

    def test_boundary_item_removed_still_navigates(self) -> None:
        page1 = keyset_paginate(
            self.data,
            self.sort,
            page_size=3,
            codec=self.codec,
            schema=SCHEMA,
        )
        remaining = [row for row in self.data if row["id"] != 3]
        page2 = keyset_paginate(
            remaining,
            self.sort,
            page_size=3,
            cursor=page1.next_cursor,
            codec=self.codec,
            schema=SCHEMA,
        )
        self.assertEqual([item["id"] for item in page2.items], [4, 5, 6])

    def test_filter_fingerprint_mismatch(self) -> None:
        page = keyset_paginate(
            self.data,
            self.sort,
            page_size=3,
            codec=self.codec,
            schema=SCHEMA,
            filter_fingerprint="a" * 64,
        )
        with self.assertRaises(CursorMismatchError):
            keyset_paginate(
                self.data,
                self.sort,
                page_size=3,
                cursor=page.next_cursor,
                codec=self.codec,
                schema=SCHEMA,
                filter_fingerprint="b" * 64,
            )

    def test_sort_fingerprint_mismatch(self) -> None:
        page = keyset_paginate(
            self.data,
            "+id",
            page_size=3,
            codec=self.codec,
            schema=SCHEMA,
        )
        with self.assertRaises(CursorMismatchError):
            keyset_paginate(
                self.data,
                "-id",
                page_size=3,
                cursor=page.next_cursor,
                codec=self.codec,
                schema=SCHEMA,
            )

    def test_missing_id_rejected_for_keyset(self) -> None:
        data = [{"id": 1, "rank": 1}, {"rank": 2}]
        with self.assertRaises(PaginationValidationError):
            keyset_paginate(
                data,
                "+rank",
                page_size=1,
                codec=self.codec,
                schema=SCHEMA,
            )

    def test_duplicate_id_rejected_for_keyset(self) -> None:
        data = [{"id": 1, "rank": 1}, {"id": 1, "rank": 2}]
        with self.assertRaises(PaginationValidationError):
            keyset_paginate(
                data,
                "+rank",
                page_size=1,
                codec=self.codec,
                schema=SCHEMA,
            )

    def test_keyset_requires_codec_and_positive_size(self) -> None:
        with self.assertRaises(PaginationValidationError):
            keyset_paginate(self.data, "+id", page_size=0, codec=self.codec, schema=SCHEMA)
        with self.assertRaises(PaginationValidationError):
            keyset_paginate(self.data, "+id", page_size=1, codec=None, schema=SCHEMA)  # type: ignore[arg-type]


class QueryEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.engine = QueryEngine(
            SCHEMA,
            secret=SECRET,
            page_size=3,
            cursor_ttl_seconds=60,
            clock=lambda: self.now,
        )

    def test_offset_apply_filter_sort_paginate(self) -> None:
        page = self.engine.apply(
            rows(10),
            "amount:gte:30",
            "-amount",
            page=2,
            page_size=3,
        )
        self.assertEqual([item["id"] for item in page.items], [7, 6, 5])
        self.assertEqual(page.total, 8)
        self.assertEqual(page.page, 2)
        self.assertEqual(page.pages, 3)
        self.assertTrue(page.has_next)
        self.assertTrue(page.has_previous)

    def test_total_count_is_before_pagination(self) -> None:
        page = self.engine.apply(rows(10), "status:eq:running", "+id", page=1, page_size=2)
        self.assertEqual(page.total, 5)
        self.assertEqual(len(page.items), 2)

    def test_engine_default_page_size(self) -> None:
        page = self.engine.apply(rows(10), "", "+id")
        self.assertEqual(page.page_size, 3)
        self.assertEqual(page.page, 1)

    def test_engine_cursor_round_trip_with_filter(self) -> None:
        first = self.engine.apply(rows(10), "status:eq:running", "+id", page_size=2)
        self.assertEqual([item["id"] for item in first.items], [1, 3])
        second = self.engine.apply(
            rows(10),
            "status:eq:running",
            "+id",
            page_size=2,
            cursor=first.next_cursor,
        )
        self.assertEqual([item["id"] for item in second.items], [5, 7])
        back = self.engine.apply(
            rows(10),
            "status:eq:running",
            "+id",
            page_size=2,
            cursor=second.previous_cursor,
        )
        self.assertEqual([item["id"] for item in back.items], [1, 3])

    def test_engine_detects_filter_mismatch(self) -> None:
        first = self.engine.apply(rows(10), "status:eq:running", "+id", page_size=2)
        with self.assertRaises(CursorMismatchError):
            self.engine.apply(
                rows(10),
                "status:eq:succeeded",
                "+id",
                page_size=2,
                cursor=first.next_cursor,
            )

    def test_engine_detects_sort_mismatch(self) -> None:
        first = self.engine.apply(rows(10), "", "+id", page_size=2)
        with self.assertRaises(CursorMismatchError):
            self.engine.apply(rows(10), "", "-id", page_size=2, cursor=first.next_cursor)

    def test_engine_cursor_expiry(self) -> None:
        first = self.engine.apply(rows(10), "", "+id", page_size=2)
        self.now = self.now + timedelta(seconds=61)
        with self.assertRaises(CursorExpiredError):
            self.engine.apply(rows(10), "", "+id", page_size=2, cursor=first.next_cursor)

    def test_engine_rejects_page_and_cursor_together(self) -> None:
        first = self.engine.apply(rows(10), "", "+id", page_size=2)
        with self.assertRaises(PaginationValidationError):
            self.engine.apply(
                rows(10),
                "",
                "+id",
                page=1,
                page_size=2,
                cursor=first.next_cursor,
            )

    def test_engine_rejects_unknown_filter_and_sort_fields(self) -> None:
        with self.assertRaises(QueryError):
            self.engine.apply(rows(10), "secret:eq:x", "+id")
        with self.assertRaises(QueryError):
            self.engine.apply(rows(10), "", "+secret")

    def test_engine_supports_sort_options(self) -> None:
        data = [
            {"id": 1, "name": "item10"},
            {"id": 2, "name": "item2"},
        ]
        engine = QueryEngine(SCHEMA, secret=SECRET, sort_options={"natural": True})
        page = engine.apply(data, "", "+name")
        self.assertEqual([item["id"] for item in page.items], [2, 1])

    def test_engine_empty_result(self) -> None:
        page = self.engine.apply(rows(3), "amount:gt:1000", "+id")
        self.assertEqual(page.items, ())
        self.assertEqual(page.total, 0)
        self.assertFalse(page.has_next)
        self.assertFalse(page.has_previous)

    def test_engine_page_size_cap(self) -> None:
        with self.assertRaises(PaginationValidationError):
            self.engine.apply(rows(10), "", "+id", page_size=101)

    def test_engine_schema_override(self) -> None:
        extra_schema = {**SCHEMA, "extra": "str"}
        page = self.engine.apply(
            [{"id": 1, "extra": "yes"}, {"id": 2, "extra": "no"}],
            "extra:eq:yes",
            "+id",
            schema=extra_schema,
        )
        self.assertEqual([item["id"] for item in page.items], [1])

    def test_engine_constructor_validation(self) -> None:
        with self.assertRaises(QueryError):
            QueryEngine(SCHEMA, secret="short")
        with self.assertRaises(QueryError):
            QueryEngine(SCHEMA, secret=SECRET, page_size=0)
        with self.assertRaises(QueryError):
            QueryEngine(SCHEMA, secret=SECRET, max_page_size=2000)

    def test_page_to_dict(self) -> None:
        page = self.engine.apply(rows(3), "", "+id", page_size=2)
        rendered = page.to_dict()
        self.assertEqual(rendered["total"], 3)
        self.assertEqual(rendered["page"], 1)
        self.assertEqual(len(rendered["items"]), 2)
        self.assertNotIn("next_cursor", rendered)


if __name__ == "__main__":
    unittest.main()

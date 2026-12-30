"""Offset pagination, signed keyset cursors, and the query engine."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from typing import Any

from .errors import (
    CursorExpiredError,
    CursorMismatchError,
    CursorTamperError,
    CursorValidationError,
    PaginationValidationError,
    QueryError,
)
from .filtering import FilterLimits, FilterExpression, normalize_schema, parse_filter
from .sorting import SortDirection, SortField, SortOptions, SortSpec, build_comparator, parse_sort, sort_records

DEFAULT_PAGE_SIZE = 25
DEFAULT_MAX_PAGE_SIZE = 100
DEFAULT_CURSOR_TTL_SECONDS = 300
MAX_CURSOR_TTL_SECONDS = 7 * 24 * 60 * 60
DEFAULT_MAX_CURSOR_LENGTH = 4096
MIN_CURSOR_SECRET_LENGTH = 16
MAX_CURSOR_SECRET_LENGTH = 4096
MAX_CURSOR_SORT_VALUES = 16
MAX_CURSOR_STRING_LENGTH = 1024
CURSOR_VERSION = 1

_FINGERPRINT_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
_TOKEN_PART_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
_SIGNATURE_LENGTH = 43


class CursorDirection(StrEnum):
    """Direction represented by a signed keyset cursor."""

    FORWARD = "forward"
    BACKWARD = "backward"


@dataclass(frozen=True, slots=True)
class Page:
    """Immutable page of query results with offset or keyset metadata."""

    items: tuple[Mapping[str, Any], ...]
    total: int
    page_size: int
    page: int | None = None
    pages: int | None = None
    has_next: bool = False
    has_previous: bool = False
    offset: int | None = None
    next_cursor: str | None = None
    previous_cursor: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", tuple(self.items))

    @property
    def has_more(self) -> bool:
        """Alias for :attr:`has_next`."""

        return self.has_next

    def to_dict(self, *, include_cursors: bool = False) -> dict[str, Any]:
        """Return a JSON-compatible page representation."""

        payload: dict[str, Any] = {
            "items": list(self.items),
            "total": self.total,
            "page_size": self.page_size,
            "has_next": self.has_next,
            "has_previous": self.has_previous,
        }
        if self.page is not None:
            payload["page"] = self.page
        if self.pages is not None:
            payload["pages"] = self.pages
        if self.offset is not None:
            payload["offset"] = self.offset
        if include_cursors:
            payload["next_cursor"] = self.next_cursor
            payload["previous_cursor"] = self.previous_cursor
        return payload


def _is_aware_datetime(value: object) -> bool:
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() is not None
    )


def _validate_scalar(value: object, *, field_name: str, allow_none: bool) -> None:
    if value is None:
        if allow_none:
            return
        raise CursorValidationError(f"{field_name} must not be null")
    if isinstance(value, bool):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CursorValidationError(f"{field_name} must be a finite number")
        return
    if isinstance(value, str):
        if len(value) > MAX_CURSOR_STRING_LENGTH:
            raise CursorValidationError(
                f"{field_name} exceeds {MAX_CURSOR_STRING_LENGTH} characters",
                details={"field": field_name, "max_length": MAX_CURSOR_STRING_LENGTH},
            )
        return
    if isinstance(value, date):
        return
    raise CursorValidationError(
        f"{field_name} must be a JSON scalar, date, or datetime",
        details={"field": field_name, "value_type": type(value).__name__},
    )


def _validate_fingerprint(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not _FINGERPRINT_PATTERN.fullmatch(value):
        raise CursorValidationError(
            f"{field_name} must be a 64-character hexadecimal SHA-256 digest",
            details={"field": field_name},
        )
    return value.lower()


@dataclass(frozen=True, slots=True)
class CursorPayload:
    """Authenticated keyset cursor payload."""

    sort_values: tuple[Any, ...]
    item_id: Any
    direction: CursorDirection
    filter_fingerprint: str
    sort_fingerprint: str
    issued_at: datetime | None = None
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        values = self.sort_values
        if not isinstance(values, tuple):
            if isinstance(values, list):
                values = tuple(values)
            else:
                raise CursorValidationError("sort_values must be a tuple")
        if len(values) > MAX_CURSOR_SORT_VALUES:
            raise CursorValidationError(
                f"sort_values exceeds {MAX_CURSOR_SORT_VALUES} entries",
                details={"max": MAX_CURSOR_SORT_VALUES},
            )
        for index, value in enumerate(values):
            _validate_scalar(value, field_name=f"sort_values[{index}]", allow_none=True)
        _validate_scalar(self.item_id, field_name="item_id", allow_none=False)
        if not isinstance(self.direction, CursorDirection):
            raise CursorValidationError(
                "direction must be a CursorDirection",
                details={"value": repr(self.direction)},
            )
        object.__setattr__(
            self,
            "filter_fingerprint",
            _validate_fingerprint(self.filter_fingerprint, field_name="filter_fingerprint"),
        )
        object.__setattr__(
            self,
            "sort_fingerprint",
            _validate_fingerprint(self.sort_fingerprint, field_name="sort_fingerprint"),
        )
        object.__setattr__(self, "sort_values", values)
        for field_name in ("issued_at", "expires_at"):
            timestamp = getattr(self, field_name)
            if timestamp is not None and not _is_aware_datetime(timestamp):
                raise CursorValidationError(f"{field_name} must be a timezone-aware datetime")
        if (
            self.issued_at is not None
            and self.expires_at is not None
            and self.expires_at <= self.issued_at
        ):
            raise CursorValidationError("expires_at must be later than issued_at")


def _encode_scalar(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            value = value.replace(tzinfo=timezone.utc)
        else:
            value = value.astimezone(timezone.utc)
        return {"t": "dt", "v": value.isoformat()}
    if isinstance(value, date):
        return {"t": "d", "v": value.isoformat()}
    if value is None or isinstance(value, (str, int, float, bool)):
        if isinstance(value, float) and not math.isfinite(value):
            raise CursorValidationError("cursor values must be finite")
        return value
    raise CursorValidationError(
        f"Unsupported cursor value type {type(value).__name__}"
    )


def _decode_scalar(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) != {"t", "v"} or not isinstance(value.get("v"), str):
            raise CursorValidationError("Malformed tagged cursor value")
        tag = value["t"]
        raw = value["v"]
        try:
            if tag == "d":
                parsed = date.fromisoformat(raw)
            elif tag == "dt":
                parsed_datetime = datetime.fromisoformat(raw)
                parsed = (
                    parsed_datetime.replace(tzinfo=timezone.utc)
                    if parsed_datetime.tzinfo is None or parsed_datetime.utcoffset() is None
                    else parsed_datetime.astimezone(timezone.utc)
                )
            else:
                raise CursorValidationError(f"Unknown cursor value tag {tag!r}")
        except ValueError as exc:
            raise CursorValidationError(f"Malformed tagged cursor value {raw!r}") from exc
        _validate_scalar(parsed, field_name="cursor_value", allow_none=False)
        return parsed
    if value is None or isinstance(value, (str, int, float, bool)):
        if isinstance(value, float) and not math.isfinite(value):
            raise CursorValidationError("Cursor numeric value must be finite")
        _validate_scalar(value, field_name="cursor_value", allow_none=True)
        return value
    raise CursorValidationError("Cursor value must be a JSON scalar or tagged date")


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Unsupported JSON constant {value!r}")


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as exc:
        raise CursorValidationError("Cursor is not valid base64url") from exc


class CursorCodec:
    """Opaque HMAC-SHA256 cursor encoder with expiry and mismatch checks."""

    def __init__(
        self,
        secret: str | bytes,
        *,
        ttl_seconds: int = DEFAULT_CURSOR_TTL_SECONDS,
        max_length: int = DEFAULT_MAX_CURSOR_LENGTH,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if isinstance(secret, str):
            secret_bytes = secret.encode("utf-8")
        elif isinstance(secret, bytes):
            secret_bytes = secret
        else:
            raise CursorValidationError("secret must be a string or bytes")
        if not (MIN_CURSOR_SECRET_LENGTH <= len(secret_bytes) <= MAX_CURSOR_SECRET_LENGTH):
            raise CursorValidationError(
                f"secret must be between {MIN_CURSOR_SECRET_LENGTH} and "
                f"{MAX_CURSOR_SECRET_LENGTH} bytes",
                details={"length": len(secret_bytes)},
            )
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
            raise CursorValidationError("ttl_seconds must be an integer")
        if not (1 <= ttl_seconds <= MAX_CURSOR_TTL_SECONDS):
            raise CursorValidationError(
                f"ttl_seconds must be between 1 and {MAX_CURSOR_TTL_SECONDS}",
                details={"ttl_seconds": repr(ttl_seconds)},
            )
        if isinstance(max_length, bool) or not isinstance(max_length, int) or max_length < 64:
            raise CursorValidationError("max_length must be an integer of at least 64")
        if clock is not None and not callable(clock):
            raise CursorValidationError("clock must be callable")
        self._secret = secret_bytes
        self._ttl_seconds = ttl_seconds
        self._max_length = max_length
        self._clock = clock

    def _now(self) -> datetime:
        value = self._clock() if self._clock is not None else datetime.now(timezone.utc)
        if not _is_aware_datetime(value):
            raise CursorValidationError("clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    def _sign(self, body: str) -> str:
        digest = hmac.new(
            self._secret,
            body.encode("ascii"),
            hashlib.sha256,
        ).digest()
        return _b64encode(digest)

    def encode(self, payload: CursorPayload) -> str:
        """Serialize and sign *payload* into an opaque cursor token."""

        if not isinstance(payload, CursorPayload):
            raise CursorValidationError("payload must be a CursorPayload")
        now = self._now()
        issued = payload.issued_at.astimezone(timezone.utc) if payload.issued_at else now
        expires = (
            payload.expires_at.astimezone(timezone.utc)
            if payload.expires_at
            else issued + timedelta(seconds=self._ttl_seconds)
        )
        if expires <= issued:
            raise CursorValidationError("cursor expiry must be later than issue time")
        issued_seconds = int(issued.timestamp())
        expires_seconds = int(expires.timestamp())
        if expires_seconds <= issued_seconds:
            raise CursorValidationError("cursor expiry is too short")
        body_payload = {
            "v": CURSOR_VERSION,
            "s": [_encode_scalar(value) for value in payload.sort_values],
            "i": _encode_scalar(payload.item_id),
            "d": payload.direction.value,
            "f": payload.filter_fingerprint,
            "o": payload.sort_fingerprint,
            "iat": issued_seconds,
            "exp": expires_seconds,
        }
        body_bytes = json.dumps(
            body_payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        body = _b64encode(body_bytes)
        token = f"{body}.{self._sign(body)}"
        if len(token) > self._max_length:
            raise CursorValidationError(
                f"cursor exceeds maximum length {self._max_length}",
                details={"length": len(token), "max_length": self._max_length},
            )
        return token

    def decode(
        self,
        token: str,
        *,
        expected_filter_fingerprint: str | None = None,
        expected_sort_fingerprint: str | None = None,
        expected_direction: CursorDirection | None = None,
    ) -> CursorPayload:
        """Verify, authenticate, and decode an opaque cursor token."""

        if not isinstance(token, str) or not token:
            raise CursorValidationError("cursor must be a non-empty string")
        if len(token) > self._max_length:
            raise CursorValidationError(
                f"cursor exceeds maximum length {self._max_length}",
                details={"length": len(token), "max_length": self._max_length},
            )
        if token.count(".") != 1:
            raise CursorValidationError("cursor must contain exactly one separator")
        body, signature = token.split(".", 1)
        if not body or not signature:
            raise CursorValidationError("cursor body and signature must be non-empty")
        if not _TOKEN_PART_PATTERN.fullmatch(body) or not _TOKEN_PART_PATTERN.fullmatch(signature):
            raise CursorValidationError("cursor contains invalid base64url characters")
        if len(signature) != _SIGNATURE_LENGTH:
            raise CursorValidationError("cursor signature has invalid length")
        expected_signature = self._sign(body)
        if not hmac.compare_digest(signature, expected_signature):
            raise CursorTamperError("cursor signature verification failed")
        try:
            body_bytes = _b64decode(body)
            decoded = json.loads(
                body_bytes.decode("utf-8"),
                parse_constant=_reject_json_constant,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise CursorValidationError("cursor body is not valid JSON") from exc
        if not isinstance(decoded, dict):
            raise CursorValidationError("cursor body must be a JSON object")
        if decoded.get("v") != CURSOR_VERSION:
            raise CursorValidationError(
                f"Unsupported cursor version {decoded.get('v')!r}"
            )
        required = {"v", "s", "i", "d", "f", "o", "iat", "exp"}
        if not required <= set(decoded):
            raise CursorValidationError("cursor body is missing required fields")
        sort_values_raw = decoded["s"]
        if not isinstance(sort_values_raw, list):
            raise CursorValidationError("cursor sort values must be a list")
        try:
            direction = CursorDirection(decoded["d"])
        except (TypeError, ValueError) as exc:
            raise CursorValidationError("cursor direction is invalid") from exc
        issued_seconds = decoded["iat"]
        expires_seconds = decoded["exp"]
        for name, value in (("iat", issued_seconds), ("exp", expires_seconds)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise CursorValidationError(f"cursor {name} must be an integer timestamp")
        try:
            issued_at = datetime.fromtimestamp(issued_seconds, tz=timezone.utc)
            expires_at = datetime.fromtimestamp(expires_seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError) as exc:
            raise CursorValidationError("cursor timestamp is out of range") from exc
        payload = CursorPayload(
            sort_values=tuple(_decode_scalar(value) for value in sort_values_raw),
            item_id=_decode_scalar(decoded["i"]),
            direction=direction,
            filter_fingerprint=decoded["f"],
            sort_fingerprint=decoded["o"],
            issued_at=issued_at,
            expires_at=expires_at,
        )
        now = self._now()
        if now >= payload.expires_at:
            raise CursorExpiredError(
                "cursor has expired",
                details={"expires_at": payload.expires_at.isoformat()},
            )
        if expected_filter_fingerprint is not None:
            expected = _validate_fingerprint(
                expected_filter_fingerprint,
                field_name="expected_filter_fingerprint",
            )
            if not hmac.compare_digest(payload.filter_fingerprint, expected):
                raise CursorMismatchError("cursor filter fingerprint does not match")
        if expected_sort_fingerprint is not None:
            expected = _validate_fingerprint(
                expected_sort_fingerprint,
                field_name="expected_sort_fingerprint",
            )
            if not hmac.compare_digest(payload.sort_fingerprint, expected):
                raise CursorMismatchError("cursor sort fingerprint does not match")
        if expected_direction is not None:
            if not isinstance(expected_direction, CursorDirection):
                raise CursorValidationError("expected_direction must be a CursorDirection")
            if payload.direction is not expected_direction:
                raise CursorMismatchError("cursor direction does not match")
        return payload


def _validate_positive_int(value: object, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PaginationValidationError(
            f"{name} must be a positive integer",
            details={"field": name, "value": repr(value)},
        )
    return value


def _validate_max_page_size(value: object) -> int:
    maximum = _validate_positive_int(value, name="max_page_size")
    if maximum > DEFAULT_MAX_PAGE_SIZE:
        raise PaginationValidationError(
            f"max_page_size must not exceed {DEFAULT_MAX_PAGE_SIZE}",
            details={"max_page_size": maximum},
        )
    return maximum


def _materialize_records(records: Iterable[Mapping[str, Any]]) -> tuple[Mapping[str, Any], ...]:
    try:
        materialized = tuple(records)
    except TypeError as exc:
        raise PaginationValidationError("records must be an iterable of mappings") from exc
    for record in materialized:
        if not isinstance(record, Mapping):
            raise PaginationValidationError("each record must be a mapping")
    return materialized


def _lookup_cursor_value(record: Mapping[str, Any], field_name: str) -> Any:
    current: Any = record
    for part in field_name.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return None
        current = current[part]
    return current


def _encode_record_cursor(
    record: Mapping[str, Any],
    *,
    non_id_fields: tuple[SortField, ...],
    direction: CursorDirection,
    codec: CursorCodec,
    filter_fingerprint: str,
    sort_fingerprint: str,
) -> str:
    return codec.encode(
        CursorPayload(
            sort_values=tuple(
                _lookup_cursor_value(record, field.field)
                for field in non_id_fields
            ),
            item_id=record["id"],
            direction=direction,
            filter_fingerprint=filter_fingerprint,
            sort_fingerprint=sort_fingerprint,
        )
    )


def offset_paginate(
    records: Sequence[Mapping[str, Any]],
    *,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_page_size: int = DEFAULT_MAX_PAGE_SIZE,
) -> Page:
    """Slice *records* with validated page/size offset pagination."""

    page = _validate_positive_int(page, name="page")
    page_size = _validate_positive_int(page_size, name="page_size")
    maximum = _validate_max_page_size(max_page_size)
    effective_size = min(page_size, maximum)
    materialized = _materialize_records(records)
    total = len(materialized)
    pages = math.ceil(total / effective_size) if total else 0
    offset = (page - 1) * effective_size
    items = materialized[offset : offset + effective_size]
    return Page(
        items=items,
        total=total,
        page=page,
        page_size=effective_size,
        pages=pages,
        has_next=offset + len(items) < total,
        has_previous=page > 1 and total > 0,
        offset=offset,
    )


def _normalize_filter_fingerprint(
    filter_fingerprint: str | None,
    schema: Mapping[str, Any],
) -> str:
    if filter_fingerprint is None:
        return parse_filter("", schema).fingerprint()
    if not isinstance(filter_fingerprint, str) or not _FINGERPRINT_PATTERN.fullmatch(
        filter_fingerprint
    ):
        raise PaginationValidationError(
            "filter_fingerprint must be a 64-character hexadecimal digest"
        )
    return filter_fingerprint.lower()


def _effective_sort_spec(
    sort_spec: SortSpec | str | None,
    schema: Mapping[str, Any],
    options: SortOptions,
) -> SortSpec:
    fields = normalize_schema(schema)
    if "id" not in fields:
        raise PaginationValidationError(
            "keyset pagination requires an allowlisted 'id' field",
            details={"field": "id"},
        )
    if isinstance(sort_spec, SortSpec):
        for field in sort_spec.fields:
            if field.field not in fields:
                raise PaginationValidationError(
                    f"Unknown sort field {field.field!r}",
                    details={"field": field.field},
                )
        parsed = sort_spec
    elif isinstance(sort_spec, str) or sort_spec is None:
        parsed = parse_sort(sort_spec, fields, options=options)
    else:
        raise PaginationValidationError("sort_spec must be a SortSpec, string, or None")
    if any(field.field == "id" for field in parsed.fields):
        return parsed
    return SortSpec((*parsed.fields, SortField("id", SortDirection.ASC)))


def keyset_paginate(
    records: Sequence[Mapping[str, Any]],
    sort_spec: SortSpec | str | None = None,
    *,
    page_size: int = DEFAULT_PAGE_SIZE,
    cursor: str | None = None,
    codec: CursorCodec | None = None,
    schema: Mapping[str, Any],
    filter_fingerprint: str | None = None,
    max_page_size: int = DEFAULT_MAX_PAGE_SIZE,
    options: SortOptions | None = None,
    nulls: str | None = None,
    case_insensitive: bool | None = None,
    natural: bool | None = None,
) -> Page:
    """Paginate an in-memory sequence by sorted ``(fields, id)`` keyset."""

    if codec is None or not isinstance(codec, CursorCodec):
        raise PaginationValidationError("keyset pagination requires a CursorCodec")
    page_size = _validate_positive_int(page_size, name="page_size")
    maximum = _validate_max_page_size(max_page_size)
    if page_size > maximum:
        raise PaginationValidationError(
            f"page_size must not exceed {maximum}",
            details={"page_size": page_size, "max_page_size": maximum},
        )
    base_options = options if options is not None else SortOptions()
    if not isinstance(base_options, SortOptions):
        raise PaginationValidationError("options must be a SortOptions instance")
    if nulls is not None or case_insensitive is not None or natural is not None:
        base_options = SortOptions(
            nulls=nulls if nulls is not None else base_options.nulls,
            case_insensitive=(
                case_insensitive
                if case_insensitive is not None
                else base_options.case_insensitive
            ),
            natural=natural if natural is not None else base_options.natural,
            max_fields=base_options.max_fields,
        )
    normalized_schema = normalize_schema(schema)
    effective = _effective_sort_spec(sort_spec, normalized_schema, base_options)
    filter_fp = _normalize_filter_fingerprint(filter_fingerprint, normalized_schema)
    sort_fp = effective.fingerprint(base_options)
    materialized = _materialize_records(records)
    total = len(materialized)

    seen_ids: set[Any] = set()
    for record in materialized:
        if "id" not in record or record["id"] is None:
            raise PaginationValidationError(
                "keyset pagination requires every record to have a non-null 'id'"
            )
        item_id = record["id"]
        try:
            duplicate = item_id in seen_ids
        except TypeError as exc:
            raise PaginationValidationError("record ids must be hashable") from exc
        if duplicate:
            raise PaginationValidationError(
                "keyset pagination requires unique record ids",
                details={"id": repr(item_id)},
            )
        seen_ids.add(item_id)

    ordered = sort_records(materialized, effective, normalized_schema, options=base_options)
    compare = build_comparator(effective, options=base_options, schema=normalized_schema)
    non_id_fields = tuple(field for field in effective.fields if field.field != "id")

    payload: CursorPayload | None = None
    boundary: dict[str, Any] | None = None
    if cursor is not None:
        payload = codec.decode(
            cursor,
            expected_filter_fingerprint=filter_fp,
            expected_sort_fingerprint=sort_fp,
        )
        if len(payload.sort_values) != len(non_id_fields):
            raise CursorMismatchError("cursor sort key does not match the active sort")
        boundary = {"id": payload.item_id}
        for field, value in zip(non_id_fields, payload.sort_values, strict=True):
            boundary[field.field] = value

    def encode_boundary(record: Mapping[str, Any], direction: CursorDirection) -> str:
        return _encode_record_cursor(
            record,
            non_id_fields=non_id_fields,
            direction=direction,
            codec=codec,
            filter_fingerprint=filter_fp,
            sort_fingerprint=sort_fp,
        )

    if payload is not None:
        assert boundary is not None
        if payload.direction is CursorDirection.BACKWARD:
            candidates = [record for record in ordered if compare(record, boundary) <= 0]
            selected = candidates[-page_size:] if candidates else []
            items_before = candidates[:-page_size] if len(candidates) > page_size else []
            has_previous = bool(items_before)
            has_next = any(compare(record, boundary) > 0 for record in ordered)
            previous_cursor = (
                encode_boundary(items_before[-1], CursorDirection.BACKWARD)
                if items_before
                else None
            )
            next_cursor = (
                encode_boundary(selected[-1], CursorDirection.FORWARD)
                if selected
                else None
            )
            return Page(
                items=tuple(selected),
                total=total,
                page_size=page_size,
                has_next=has_next,
                has_previous=has_previous,
                next_cursor=next_cursor,
                previous_cursor=previous_cursor,
            )
        candidates = [record for record in ordered if compare(record, boundary) > 0]
    else:
        candidates = list(ordered)
    selected = candidates[:page_size]
    has_next = len(candidates) > page_size
    if selected:
        items_before = [record for record in ordered if compare(record, selected[0]) < 0]
        has_previous = bool(items_before)
        previous_cursor = (
            encode_boundary(items_before[-1], CursorDirection.BACKWARD)
            if items_before
            else None
        )
        next_cursor = encode_boundary(selected[-1], CursorDirection.FORWARD)
    elif payload is not None and boundary is not None:
        items_before = [record for record in ordered if compare(record, boundary) <= 0]
        has_previous = bool(items_before)
        previous_cursor = (
            encode_boundary(items_before[-1], CursorDirection.BACKWARD)
            if items_before
            else None
        )
        next_cursor = None
    else:
        has_previous = False
        previous_cursor = None
        next_cursor = None
    return Page(
        items=tuple(selected),
        total=total,
        page_size=page_size,
        has_next=has_next,
        has_previous=has_previous,
        next_cursor=next_cursor,
        previous_cursor=previous_cursor,
    )


class QueryEngine:
    """Apply filter, sort, and offset or keyset pagination to in-memory records."""

    def __init__(
        self,
        schema: Mapping[str, Any],
        *,
        secret: str | bytes,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_page_size: int = DEFAULT_MAX_PAGE_SIZE,
        cursor_ttl_seconds: int = DEFAULT_CURSOR_TTL_SECONDS,
        filter_limits: FilterLimits | None = None,
        sort_options: SortOptions | Mapping[str, Any] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._schema = normalize_schema(schema)
        self._max_page_size = _validate_max_page_size(max_page_size)
        self._page_size = _validate_positive_int(page_size, name="page_size")
        if self._page_size > self._max_page_size:
            raise PaginationValidationError(
                f"page_size must not exceed max_page_size ({self._max_page_size})",
                details={"page_size": self._page_size, "max_page_size": self._max_page_size},
            )
        self._codec = CursorCodec(
            secret,
            ttl_seconds=cursor_ttl_seconds,
            clock=clock,
        )
        if filter_limits is None:
            self._filter_limits = FilterLimits()
        elif isinstance(filter_limits, FilterLimits):
            self._filter_limits = filter_limits
        else:
            raise QueryError("filter_limits must be a FilterLimits instance")
        if sort_options is None:
            self._sort_options = SortOptions()
        elif isinstance(sort_options, SortOptions):
            self._sort_options = sort_options
        elif isinstance(sort_options, Mapping):
            try:
                self._sort_options = SortOptions(**dict(sort_options))
            except TypeError as exc:
                raise QueryError("Invalid sort_options") from exc
        else:
            raise QueryError("sort_options must be a SortOptions instance or mapping")

    @property
    def schema(self) -> Mapping[str, Any]:
        """Return the normalized allowlisted schema."""

        return self._schema

    def apply(
        self,
        records: Sequence[Mapping[str, Any]],
        filter_str: str | None = None,
        sort_str: SortSpec | str | None = None,
        *,
        page: int | None = None,
        page_size: int | None = None,
        cursor: str | None = None,
        schema: Mapping[str, Any] | None = None,
        pagination: str | None = None,
    ) -> Page:
        """Filter, sort, and paginate *records*, returning a :class:`Page`."""

        if pagination not in (None, "offset", "cursor"):
            raise PaginationValidationError("pagination must be 'offset', 'cursor', or None")
        if page is not None and cursor is not None:
            raise PaginationValidationError("page and cursor cannot be combined")
        if pagination == "offset" and cursor is not None:
            raise PaginationValidationError("cursor cannot be used with offset pagination")
        if pagination == "cursor" and page is not None:
            raise PaginationValidationError("page cannot be used with cursor pagination")
        mode = "cursor" if pagination == "cursor" or cursor is not None else "offset"
        size = self._page_size if page_size is None else page_size
        size = _validate_positive_int(size, name="page_size")
        if size > self._max_page_size:
            raise PaginationValidationError(
                f"page_size must not exceed {self._max_page_size}",
                details={"page_size": size, "max_page_size": self._max_page_size},
            )
        active_schema = self._schema if schema is None else normalize_schema(schema)
        expression = parse_filter(
            filter_str,
            active_schema,
            limits=self._filter_limits,
        )
        materialized = _materialize_records(records)
        filtered = [record for record in materialized if expression(record)]
        if mode == "cursor":
            return keyset_paginate(
                filtered,
                sort_str,
                page_size=size,
                cursor=cursor,
                codec=self._codec,
                schema=active_schema,
                filter_fingerprint=expression.fingerprint(),
                max_page_size=self._max_page_size,
                options=self._sort_options,
            )
        if sort_str is None or (isinstance(sort_str, str) and not sort_str.strip()):
            sorted_records: list[Mapping[str, Any]] = list(filtered)
        else:
            sorted_records = sort_records(
                filtered,
                sort_str,
                active_schema,
                options=self._sort_options,
            )
        offset_page = offset_paginate(
            sorted_records,
            page=1 if page is None else page,
            page_size=size,
            max_page_size=self._max_page_size,
        )
        if "id" not in active_schema:
            return offset_page
        effective = _effective_sort_spec(sort_str, active_schema, self._sort_options)
        non_id_fields = tuple(field for field in effective.fields if field.field != "id")
        filter_fp = expression.fingerprint()
        sort_fp = effective.fingerprint(self._sort_options)
        next_cursor = None
        if (
            offset_page.has_next
            and offset_page.items
            and offset_page.items[-1].get("id") is not None
        ):
            next_cursor = _encode_record_cursor(
                offset_page.items[-1],
                non_id_fields=non_id_fields,
                direction=CursorDirection.FORWARD,
                codec=self._codec,
                filter_fingerprint=filter_fp,
                sort_fingerprint=sort_fp,
            )
        previous_cursor = None
        if offset_page.has_previous and offset_page.offset:
            boundary_index = min(offset_page.offset, len(sorted_records)) - 1
            if boundary_index >= 0 and sorted_records[boundary_index].get("id") is not None:
                previous_cursor = _encode_record_cursor(
                    sorted_records[boundary_index],
                    non_id_fields=non_id_fields,
                    direction=CursorDirection.BACKWARD,
                    codec=self._codec,
                    filter_fingerprint=filter_fp,
                    sort_fingerprint=sort_fp,
                )
        if next_cursor is None and previous_cursor is None:
            return offset_page
        return Page(
            items=offset_page.items,
            total=offset_page.total,
            page_size=offset_page.page_size,
            page=offset_page.page,
            pages=offset_page.pages,
            has_next=offset_page.has_next,
            has_previous=offset_page.has_previous,
            offset=offset_page.offset,
            next_cursor=next_cursor,
            previous_cursor=previous_cursor,
        )


__all__ = [
    "CURSOR_VERSION",
    "CursorCodec",
    "CursorDirection",
    "CursorPayload",
    "DEFAULT_CURSOR_TTL_SECONDS",
    "DEFAULT_MAX_CURSOR_LENGTH",
    "DEFAULT_MAX_PAGE_SIZE",
    "DEFAULT_PAGE_SIZE",
    "MAX_CURSOR_SECRET_LENGTH",
    "MAX_CURSOR_SORT_VALUES",
    "MAX_CURSOR_STRING_LENGTH",
    "MAX_CURSOR_TTL_SECONDS",
    "MIN_CURSOR_SECRET_LENGTH",
    "Page",
    "QueryEngine",
    "keyset_paginate",
    "offset_paginate",
]

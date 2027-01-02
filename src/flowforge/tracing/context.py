"""Context-local tracing state and W3C HTTP header propagation."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, MutableMapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any
from urllib.parse import quote, unquote

from .errors import (
    InvalidBaggageError,
    InvalidTraceParentError,
    InvalidTraceStateError,
)
from .models import SpanContext, TraceState, parse_traceparent

TRACEPARENT_HEADER = "traceparent"
TRACESTATE_HEADER = "tracestate"
BAGGAGE_HEADER = "baggage"

_BAGGAGE_KEY_PATTERN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_BAGGAGE_PERCENT_PATTERN = re.compile(r"%(?![0-9A-Fa-f]{2})")
_BAGGAGE_PROPERTY_KEY_PATTERN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_BAGGAGE_PROPERTY_VALUE_PATTERN = re.compile(
    r"^[\x21-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]*$"
)
_BAGGAGE_VALUE_SAFE = "!#$%&'()*+-./:<>?[]^_`{|}~"

_CURRENT_CONTEXT: ContextVar[SpanContext | None] = ContextVar(
    "flowforge_tracing_current_context",
    default=None,
)
def _validate_baggage_key(key: object) -> str:
    if not isinstance(key, str) or _BAGGAGE_KEY_PATTERN.fullmatch(key) is None:
        raise InvalidBaggageError(
            f"Invalid baggage key {key!r}",
            value=key,
        )
    return key


def _validate_baggage_value(value: object) -> str:
    if not isinstance(value, str) or any(
        ord(character) < 0x20 or ord(character) == 0x7F for character in value
    ):
        raise InvalidBaggageError(
            f"Invalid baggage value {value!r}",
            value=value,
        )
    return value


def _decode_baggage_component(value: str, *, field_name: str) -> str:
    if _BAGGAGE_PERCENT_PATTERN.search(value) is not None:
        raise InvalidBaggageError(
            f"Baggage {field_name} contains invalid percent-encoding",
            value=value,
        )
    try:
        decoded = unquote(value, encoding="utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise InvalidBaggageError(
            f"Baggage {field_name} is not valid UTF-8 after decoding",
            value=value,
        ) from exc
    return decoded


def _encode_baggage_component(value: str) -> str:
    return quote(value, safe=_BAGGAGE_VALUE_SAFE, encoding="utf-8", errors="strict")


def _validate_baggage_properties(raw_properties: str) -> None:
    if not raw_properties.strip():
        return
    for property_item in raw_properties.split(";"):
        property_item = property_item.strip()
        if not property_item or "=" not in property_item:
            raise InvalidBaggageError(
                "Baggage properties must use key=value syntax",
                value=raw_properties,
            )
        property_key, property_value = property_item.split("=", 1)
        if _BAGGAGE_PROPERTY_KEY_PATTERN.fullmatch(property_key) is None:
            raise InvalidBaggageError(
                f"Invalid baggage property key {property_key!r}",
                value=raw_properties,
            )
        if _BAGGAGE_PROPERTY_VALUE_PATTERN.fullmatch(property_value) is None:
            raise InvalidBaggageError(
                f"Invalid baggage property value {property_value!r}",
                value=raw_properties,
            )


@dataclass(frozen=True, slots=True)
class Baggage:
    """Immutable ordered collection of validated W3C baggage entries."""

    entries: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        raw_entries: object = self.entries
        if isinstance(raw_entries, Baggage):
            normalized_items = raw_entries.entries
        elif isinstance(raw_entries, Mapping):
            normalized_items = tuple(raw_entries.items())
        elif isinstance(raw_entries, (list, tuple)):
            normalized_items = tuple(raw_entries)
        else:
            raise InvalidBaggageError(
                "Baggage entries must be a mapping or sequence of pairs"
            )
        seen: set[str] = set()
        normalized: list[tuple[str, str]] = []
        for item in normalized_items:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise InvalidBaggageError(
                    "Each baggage entry must be a key/value pair",
                    value=item,
                )
            key = _validate_baggage_key(item[0])
            value = _validate_baggage_value(item[1])
            if key in seen:
                raise InvalidBaggageError(f"Duplicate baggage key {key!r}", value=key)
            seen.add(key)
            normalized.append((key, value))
        object.__setattr__(self, "entries", tuple(normalized))

    @classmethod
    def from_mapping(cls, values: Mapping[str, str] | None) -> Baggage:
        """Build baggage from a mapping."""

        return cls({} if values is None else dict(values))

    @classmethod
    def from_header(cls, value: str | None) -> Baggage:
        """Parse a W3C ``baggage`` header into validated entries."""

        if value is None or not value.strip():
            return cls()
        if not isinstance(value, str):
            raise InvalidBaggageError("Baggage header must be a string", value=value)
        entries: list[tuple[str, str]] = []
        for raw_member in value.split(","):
            member = raw_member.strip()
            if not member:
                raise InvalidBaggageError("Baggage header contains an empty member", value=value)
            member_without_properties, separator, properties = member.partition(";")
            if separator:
                _validate_baggage_properties(properties)
            if "=" not in member_without_properties:
                raise InvalidBaggageError(
                    "Each baggage member must use key=value syntax",
                    value=value,
                )
            raw_encoded_key, raw_encoded_value = member_without_properties.split("=", 1)
            encoded_key = raw_encoded_key.strip()
            encoded_value = raw_encoded_value.strip()
            decoded_key = _decode_baggage_component(encoded_key, field_name="key")
            decoded_value = _decode_baggage_component(encoded_value, field_name="value")
            _validate_baggage_key(decoded_key)
            _validate_baggage_value(decoded_value)
            entries.append((decoded_key, decoded_value))
        return cls(tuple(entries))

    def to_header(self) -> str:
        """Serialize baggage to a W3C ``baggage`` header value."""

        return ",".join(
            f"{_encode_baggage_component(key)}={_encode_baggage_component(value)}"
            for key, value in self.entries
        )

    def get(self, key: str, default: str | None = None) -> str | None:
        for entry_key, value in self.entries:
            if entry_key == key:
                return value
        return default

    def __getitem__(self, key: str) -> str:
        value = self.get(key)
        if value is None:
            raise KeyError(key)
        return value

    def __contains__(self, key: object) -> bool:
        return any(entry_key == key for entry_key, _ in self.entries)

    def __iter__(self) -> Iterator[str]:
        return (key for key, _ in self.entries)

    def __len__(self) -> int:
        return len(self.entries)

    def items(self) -> tuple[tuple[str, str], ...]:
        return self.entries

    def keys(self) -> tuple[str, ...]:
        return tuple(key for key, _ in self.entries)

    def values(self) -> tuple[str, ...]:
        return tuple(value for _, value in self.entries)

    def as_dict(self) -> dict[str, str]:
        return dict(self.entries)

    def set(self, key: str, value: str) -> Baggage:
        """Return new baggage with one key added or replaced in place."""

        normalized_key = _validate_baggage_key(key)
        normalized_value = _validate_baggage_value(value)
        replaced = False
        updated: list[tuple[str, str]] = []
        for existing_key, existing_value in self.entries:
            if existing_key == normalized_key:
                updated.append((normalized_key, normalized_value))
                replaced = True
            else:
                updated.append((existing_key, existing_value))
        if not replaced:
            updated.append((normalized_key, normalized_value))
        return Baggage(tuple(updated))

    def delete(self, key: str) -> Baggage:
        """Return new baggage without the given key."""

        return Baggage(tuple(item for item in self.entries if item[0] != key))

    def merge(self, other: Baggage | Mapping[str, str], *, overwrite: bool = True) -> Baggage:
        """Return new baggage combining this instance and another source."""

        incoming = other if isinstance(other, Baggage) else Baggage(dict(other))
        merged = self
        for key, value in incoming.entries:
            if key in merged:
                if overwrite:
                    merged = merged.set(key, value)
            else:
                merged = Baggage((*merged.entries, (key, value)))
        return merged


_CURRENT_BAGGAGE: ContextVar[Baggage] = ContextVar(
    "flowforge_tracing_current_baggage",
    default=Baggage(),
)


def get_current_context() -> SpanContext | None:
    """Return the context-local active span context, if any."""

    return _CURRENT_CONTEXT.get()


def set_current_context(context: SpanContext | None) -> Token[SpanContext | None]:
    """Set the context-local active span context and return a reset token."""

    if context is not None and not isinstance(context, SpanContext):
        raise InvalidTraceParentError(
            "Active context must be a SpanContext or None",
            value=type(context).__name__,
        )
    return _CURRENT_CONTEXT.set(context)


def attach_context(context: SpanContext | None) -> Token[SpanContext | None]:
    """Alias for :func:`set_current_context` suitable for manual attach/detach."""

    return set_current_context(context)


def detach_context(token: Token[SpanContext | None]) -> None:
    """Restore a context-local value using a token from attach/set."""

    _CURRENT_CONTEXT.reset(token)


@contextmanager
def use_context(context: SpanContext | None) -> Iterator[SpanContext | None]:
    """Run a block with a temporary context-local span context."""

    token = set_current_context(context)
    try:
        yield context
    finally:
        detach_context(token)


def get_current_baggage() -> Baggage:
    """Return context-local baggage."""

    return _CURRENT_BAGGAGE.get()


def set_current_baggage(baggage: Baggage) -> Token[Baggage]:
    """Set context-local baggage and return a reset token."""

    if not isinstance(baggage, Baggage):
        raise InvalidBaggageError(
            "Active baggage must be a Baggage instance",
            value=type(baggage).__name__,
        )
    return _CURRENT_BAGGAGE.set(baggage)


def attach_baggage(baggage: Baggage) -> Token[Baggage]:
    """Attach baggage to the current context and return a reset token."""

    return set_current_baggage(baggage)


def detach_baggage(token: Token[Baggage]) -> None:
    """Restore context-local baggage using an attach token."""

    _CURRENT_BAGGAGE.reset(token)


@contextmanager
def use_baggage(baggage: Baggage) -> Iterator[Baggage]:
    """Run a block with temporary context-local baggage."""

    token = set_current_baggage(baggage)
    try:
        yield baggage
    finally:
        detach_baggage(token)


def _header_lookup(headers: Mapping[str, object], name: str) -> str | None:
    lowered = name.lower()
    found: str | None = None
    for raw_key, raw_value in headers.items():
        if not isinstance(raw_key, str):
            continue
        if raw_key.lower() == lowered and raw_value is not None:
            if not isinstance(raw_value, str):
                error_type = (
                    InvalidBaggageError
                    if lowered == BAGGAGE_HEADER
                    else InvalidTraceParentError
                )
                raise error_type(
                    f"Header {name!r} must have a string value",
                    value=type(raw_value).__name__,
                )
            found = raw_value
    return found


@dataclass(frozen=True, slots=True)
class ExtractedContext:
    """Result of extracting distributed trace and baggage headers."""

    context: SpanContext | None = None
    baggage: Baggage = field(default_factory=Baggage)

    @property
    def trace_id(self):
        return None if self.context is None else self.context.trace_id

    @property
    def span_id(self):
        return None if self.context is None else self.context.span_id

    @property
    def sampled(self) -> bool | None:
        return None if self.context is None else self.context.sampled

    @property
    def tracestate(self) -> TraceState | None:
        return None if self.context is None else self.context.tracestate

    @property
    def traceparent(self) -> str | None:
        return None if self.context is None else self.context.to_traceparent()

    def __iter__(self) -> Iterator[SpanContext | None | Baggage]:
        yield self.context
        yield self.baggage


def extract_context(
    headers: Mapping[str, str],
    *,
    ignore_invalid: bool = False,
) -> SpanContext | None:
    """Extract a span context from traceparent/tracestate HTTP headers."""

    if not isinstance(headers, Mapping):
        raise InvalidTraceParentError(
            "HTTP headers must be a mapping",
            value=type(headers).__name__,
        )
    raw_traceparent = _header_lookup(headers, TRACEPARENT_HEADER)
    if raw_traceparent is None or not raw_traceparent.strip():
        return None
    try:
        parent = parse_traceparent(raw_traceparent)
        raw_tracestate = _header_lookup(headers, TRACESTATE_HEADER)
        tracestate = TraceState.from_header(raw_tracestate)
    except (InvalidTraceParentError, InvalidTraceStateError):
        if ignore_invalid:
            return None
        raise
    return SpanContext(
        trace_id=parent.trace_id,
        span_id=parent.span_id,
        sampled=parent.sampled,
        tracestate=tracestate,
    )


def extract_baggage(
    headers: Mapping[str, str],
    *,
    ignore_invalid: bool = False,
) -> Baggage:
    """Extract baggage from HTTP headers."""

    if not isinstance(headers, Mapping):
        raise InvalidBaggageError("HTTP headers must be a mapping")
    raw_baggage = _header_lookup(headers, BAGGAGE_HEADER)
    if raw_baggage is None:
        return Baggage()
    try:
        return Baggage.from_header(raw_baggage)
    except InvalidBaggageError:
        if ignore_invalid:
            return Baggage()
        raise


def extract_headers(
    headers: Mapping[str, str],
    *,
    ignore_invalid: bool = False,
) -> ExtractedContext:
    """Extract both trace context and baggage from HTTP headers."""

    return ExtractedContext(
        context=extract_context(headers, ignore_invalid=ignore_invalid),
        baggage=extract_baggage(headers, ignore_invalid=ignore_invalid),
    )


def inject_headers(
    carrier: MutableMapping[str, str] | None = None,
    context: SpanContext | None = None,
    *,
    baggage: Baggage | None = None,
    include_baggage: bool = True,
) -> dict[str, str]:
    """Inject traceparent, tracestate, and baggage into a header mapping."""

    if carrier is None:
        target: MutableMapping[str, str] = {}
    elif isinstance(carrier, MutableMapping):
        target = carrier
    else:
        raise InvalidTraceParentError(
            "Header carrier must be a mutable mapping",
            value=type(carrier).__name__,
        )
    active_context = get_current_context() if context is None else context
    if active_context is not None:
        if not isinstance(active_context, SpanContext):
            raise InvalidTraceParentError(
                "Injected context must be a SpanContext",
                value=type(active_context).__name__,
            )
        target[TRACEPARENT_HEADER] = active_context.to_traceparent()
        tracestate_header = active_context.tracestate.to_header()
        if tracestate_header:
            target[TRACESTATE_HEADER] = tracestate_header
        elif TRACESTATE_HEADER in target:
            del target[TRACESTATE_HEADER]
    if include_baggage:
        active_baggage = get_current_baggage() if baggage is None else baggage
        if not isinstance(active_baggage, Baggage):
            raise InvalidBaggageError(
                "Injected baggage must be a Baggage instance",
                value=type(active_baggage).__name__,
            )
        baggage_header = active_baggage.to_header()
        if baggage_header:
            target[BAGGAGE_HEADER] = baggage_header
        elif BAGGAGE_HEADER in target:
            del target[BAGGAGE_HEADER]
    return dict(target)


def inject(
    carrier: MutableMapping[str, str] | None = None,
    context: SpanContext | None = None,
    *,
    baggage: Baggage | None = None,
    include_baggage: bool = True,
) -> dict[str, str]:
    """Alias for :func:`inject_headers`."""

    return inject_headers(
        carrier,
        context,
        baggage=baggage,
        include_baggage=include_baggage,
    )


def extract(
    headers: Mapping[str, str],
    *,
    ignore_invalid: bool = False,
) -> ExtractedContext:
    """Alias for :func:`extract_headers`."""

    return extract_headers(headers, ignore_invalid=ignore_invalid)


__all__ = [
    "BAGGAGE_HEADER",
    "Baggage",
    "ExtractedContext",
    "TRACEPARENT_HEADER",
    "TRACESTATE_HEADER",
    "attach_baggage",
    "attach_context",
    "detach_baggage",
    "detach_context",
    "extract",
    "extract_baggage",
    "extract_context",
    "extract_headers",
    "get_current_baggage",
    "get_current_context",
    "inject",
    "inject_headers",
    "set_current_baggage",
    "set_current_context",
    "use_baggage",
    "use_context",
]

"""Server-Sent Events encoding, incremental decoding, and resume helpers."""

from __future__ import annotations

import codecs
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .events import EventValidationError, RunEvent, RunEventType, StreamingError, thaw_payload


class SSEDecodeError(StreamingError, ValueError):
    """Raised when an SSE byte stream cannot be decoded as UTF-8."""


DEFAULT_HEARTBEAT_COMMENT = "heartbeat"
DEFAULT_RETRY_MS = 3000


def _validate_single_line(value: object, name: str, *, allow_empty: bool = True) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise EventValidationError(f"{name} must be a string or integer")
    text = str(value)
    if "\r" in text or "\n" in text or "\x00" in text:
        raise EventValidationError(f"{name} must be a single line without NUL characters")
    if not allow_empty and not text:
        raise EventValidationError(f"{name} must be non-empty")
    return text


def _serialize_data(data: Any) -> str:
    if isinstance(data, str):
        return data
    if isinstance(data, (bytes, bytearray, memoryview)):
        try:
            return bytes(data).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise EventValidationError("binary data must be valid UTF-8") from exc
    if isinstance(data, RunEvent):
        value = data.to_dict()
    elif isinstance(data, Mapping):
        value = thaw_payload(data)
    else:
        value = data
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise EventValidationError(f"SSE data is not JSON serializable: {exc}") from exc


def _normalize_comment(comment: str) -> str:
    if not isinstance(comment, str):
        raise EventValidationError("comment must be a string")
    text = comment.replace("\r\n", "\n").replace("\r", "\n")
    if "\x00" in text:
        raise EventValidationError("comment must not contain NUL characters")
    return text


def encode_comment(comment: str = DEFAULT_HEARTBEAT_COMMENT) -> bytes:
    """Encode one or more SSE comment lines ending with a blank line."""

    text = _normalize_comment(comment)
    lines = [f": {line}" if line else ":" for line in text.split("\n")]
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def heartbeat_comment(comment: str = DEFAULT_HEARTBEAT_COMMENT) -> bytes:
    return encode_comment(comment)


@dataclass(frozen=True)
class SSEEvent:
    """One decoded SSE event block."""

    data: str
    event: str | None = None
    id: str | None = None
    retry: int | None = None
    comments: tuple[str, ...] = field(default_factory=tuple)

    @property
    def event_type(self) -> str:
        return self.event or "message"

    def json(self) -> Any:
        return json.loads(self.data)


def encode_event(
    data: Any = None,
    *,
    event: str | RunEventType | None = None,
    id: str | int | None = None,
    retry: int | None = None,
    comments: str | Sequence[str] | None = None,
) -> bytes:
    """Encode an SSE event, splitting multi-line data into ``data:`` lines.

    ``data`` may be a string, :class:`RunEvent`, mapping, or JSON-serializable
    value. ``RunEvent`` inputs automatically populate ``event``, ``id`` (from
    ``seq``), and JSON ``data`` when those fields are not supplied explicitly.
    """

    if isinstance(data, RunEvent):
        if event is None:
            event = data.event
        if id is None:
            id = str(data.seq)
        text = _serialize_data(data)
    elif data is None:
        text = ""
    else:
        text = _serialize_data(data)

    lines: list[str] = []
    if comments is not None:
        raw_comments = [comments] if isinstance(comments, str) else list(comments)
        for comment in raw_comments:
            if not isinstance(comment, str):
                raise EventValidationError("comments must contain only strings")
            normalized = _normalize_comment(comment)
            for line in normalized.split("\n"):
                lines.append(f": {line}" if line else ":")
    if id is not None:
        lines.append(f"id: {_validate_single_line(id, 'id')}")
    if event is not None:
        event_name = event.value if isinstance(event, RunEventType) else event
        lines.append(f"event: {_validate_single_line(event_name, 'event', allow_empty=False)}")
    if retry is not None:
        if isinstance(retry, bool) or not isinstance(retry, int) or retry < 0:
            raise EventValidationError("retry must be a non-negative integer")
        lines.append(f"retry: {retry}")

    normalized_text = text.replace("\r\n", "\n").replace("\r", "\n")
    for data_line in normalized_text.split("\n"):
        lines.append(f"data: {data_line}" if data_line else "data:")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def encode_run_event(event: RunEvent, *, retry: int | None = None) -> bytes:
    """Encode a :class:`RunEvent` with its SSE id set to ``seq``."""

    return encode_event(event, retry=retry)


def _strip_one_space(value: str) -> str:
    return value[1:] if value.startswith(" ") else value


def _parse_field(line: str) -> tuple[str, str]:
    if line.startswith(":"):
        return "comment", _strip_one_space(line[1:])
    if ":" in line:
        field_name, value = line.split(":", 1)
        return field_name, _strip_one_space(value)
    return line, ""


class SSEDecoder:
    """Incremental Server-Sent Events parser tolerant of arbitrary chunking."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self._buffer = ""
        self._bom_checked = False
        self._data_lines: list[str] = []
        self._event_name: str | None = None
        self._event_id: str | None = None
        self._event_retry: int | None = None
        self._comments: list[str] = []
        self.last_event_id: str | None = None
        self.retry: int | None = None
        self.last_comments: tuple[str, ...] = ()

    @property
    def buffered_text(self) -> str:
        return self._buffer

    def _append_text(self, text: str) -> None:
        if not text:
            return
        if not self._bom_checked:
            self._bom_checked = True
            if text.startswith("\ufeff"):
                text = text[1:]
        self._buffer += text

    def _extract_lines(self, *, final: bool) -> list[str]:
        lines: list[str] = []
        start = 0
        index = 0
        length = len(self._buffer)
        while index < length:
            char = self._buffer[index]
            if char == "\n":
                lines.append(self._buffer[start:index])
                index += 1
                start = index
                continue
            if char == "\r":
                if index + 1 >= length and not final:
                    break
                lines.append(self._buffer[start:index])
                if index + 1 < length and self._buffer[index + 1] == "\n":
                    index += 2
                else:
                    index += 1
                start = index
                continue
            index += 1
        self._buffer = self._buffer[start:]
        if final and self._buffer:
            lines.append(self._buffer)
            self._buffer = ""
        return lines

    def _reset_block(self) -> None:
        self._data_lines = []
        self._event_name = None
        self._event_id = None
        self._event_retry = None
        self._comments = []

    def _dispatch(self) -> SSEEvent | None:
        comments = tuple(self._comments)
        if comments:
            self.last_comments = comments
        if not self._data_lines:
            self._reset_block()
            return None
        event = SSEEvent(
            data="\n".join(self._data_lines),
            event=self._event_name,
            id=self._event_id if self._event_id is not None else self.last_event_id,
            retry=self._event_retry,
            comments=comments,
        )
        self._reset_block()
        return event

    def _process_line(self, line: str) -> SSEEvent | None:
        if line == "":
            return self._dispatch()
        field_name, value = _parse_field(line)
        if field_name == "comment":
            self._comments.append(value)
        elif field_name == "data":
            self._data_lines.append(value)
        elif field_name == "event":
            self._event_name = value
        elif field_name == "id":
            if "\x00" not in value:
                self._event_id = value
                self.last_event_id = value or None
        elif field_name == "retry":
            if value.isdigit():
                self._event_retry = int(value)
                self.retry = self._event_retry
        return None

    def feed(self, chunk: bytes | bytearray | memoryview | str, *, final: bool = False) -> list[SSEEvent]:
        """Feed a chunk and return all events completed by it."""

        if isinstance(chunk, str):
            text = chunk
        elif isinstance(chunk, (bytes, bytearray, memoryview)):
            try:
                text = self._decoder.decode(bytes(chunk), final=final)
            except UnicodeDecodeError as exc:
                raise SSEDecodeError(f"invalid UTF-8 in SSE stream: {exc}") from exc
        else:
            raise TypeError("SSE chunks must be bytes or str")
        self._append_text(text)
        lines = self._extract_lines(final=final)
        events: list[SSEEvent] = []
        for line in lines:
            event = self._process_line(line)
            if event is not None:
                events.append(event)
        return events

    def flush(self) -> list[SSEEvent]:
        """Flush decoder state at end of stream."""

        try:
            text = self._decoder.decode(b"", final=True)
        except UnicodeDecodeError as exc:
            raise SSEDecodeError(f"incomplete UTF-8 at end of SSE stream: {exc}") from exc
        self._append_text(text)
        lines = self._extract_lines(final=True)
        events: list[SSEEvent] = []
        for line in lines:
            event = self._process_line(line)
            if event is not None:
                events.append(event)
        pending = self._dispatch()
        if pending is not None:
            events.append(pending)
        return events

    def reset(self) -> None:
        self.__init__()  # type: ignore[misc]


def decode_events(raw: bytes | str) -> list[SSEEvent]:
    """Decode a complete SSE payload in one call."""

    decoder = SSEDecoder()
    events = decoder.feed(raw)
    events.extend(decoder.flush())
    return events


def parse_last_event_id(raw: bytes | str) -> str | None:
    """Parse the last ``id:`` field from an SSE payload (or a raw header value)."""

    if isinstance(raw, (bytes, bytearray, memoryview)):
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SSEDecodeError(f"invalid UTF-8 in Last-Event-ID payload: {exc}") from exc
    elif isinstance(raw, str):
        text = raw
    else:
        raise TypeError("raw must be bytes or str")

    if text.startswith("\ufeff"):
        text = text[1:]
    if "\n" in text or "\r" in text or text.startswith("id:"):
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        last: str | None = None
        for line in normalized.split("\n"):
            field_name, value = _parse_field(line)
            if field_name == "id" and "\x00" not in value:
                last = value
        return last if last else None
    candidate = text.strip()
    return candidate or None


def parse_last_event_seq(raw: bytes | str) -> int | None:
    """Parse a numeric Last-Event-ID and return it as ``seq`` or ``None``."""

    value = parse_last_event_id(raw)
    if value is None:
        return None
    try:
        seq = int(value)
    except ValueError as exc:
        raise EventValidationError(f"Last-Event-ID is not an integer sequence: {value!r}") from exc
    if seq < 0:
        raise EventValidationError("Last-Event-ID sequence must be non-negative")
    return seq


__all__ = [
    "DEFAULT_HEARTBEAT_COMMENT",
    "DEFAULT_RETRY_MS",
    "SSEDecodeError",
    "SSEDecoder",
    "SSEEvent",
    "decode_events",
    "encode_comment",
    "encode_event",
    "encode_run_event",
    "heartbeat_comment",
    "parse_last_event_id",
    "parse_last_event_seq",
]

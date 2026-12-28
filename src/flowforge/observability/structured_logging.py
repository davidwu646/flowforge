"""Single-line JSON log formatting with recursive sensitive-value masking."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Literal, cast

MASKED_VALUE = "***"

_RESERVED_LOG_FIELDS: frozenset[str] = frozenset(
    {"timestamp", "level", "logger", "message"}
)
_STANDARD_RECORD_FIELDS: frozenset[str] = frozenset(
    {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "taskName",
        "message",
        "asctime",
    }
)
_SENSITIVE_KEY_FRAGMENTS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "authorization",
    "credential",
    "privatekey",
    "accesskey",
    "cookie",
)


def _is_sensitive_key(key: str) -> bool:
    compact = "".join(character for character in key.lower() if character.isalnum())
    return any(fragment in compact for fragment in _SENSITIVE_KEY_FRAGMENTS)


def redact_sensitive(value: Any, *, _active: set[int] | None = None) -> Any:
    """Return a copy with values under sensitive keys replaced by ``***``."""

    active = set() if _active is None else _active
    if isinstance(value, Mapping):
        object_id = id(value)
        if object_id in active:
            return "<circular>"
        active.add(object_id)
        try:
            redacted: dict[str, Any] = {}
            for raw_key, nested in value.items():
                key = raw_key if isinstance(raw_key, str) else str(raw_key)
                redacted[key] = (
                    MASKED_VALUE
                    if _is_sensitive_key(key)
                    else redact_sensitive(nested, _active=active)
                )
            return redacted
        finally:
            active.remove(object_id)
    if isinstance(value, (list, tuple, set, frozenset)):
        object_id = id(value)
        if object_id in active:
            return "<circular>"
        active.add(object_id)
        try:
            return [redact_sensitive(item, _active=active) for item in value]
        finally:
            active.remove(object_id)
    return value


def _json_default(value: Any) -> str:
    return str(value)


class JsonLogFormatter(logging.Formatter):
    """Format log records as one-line JSON with recursive secret redaction."""

    def __init__(
        self,
        fmt: str | None = None,
        datefmt: str | None = None,
        style: Literal["%", "{", "$"] = "%",
        validate: bool = True,
        *,
        defaults: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(
            fmt=fmt,
            datefmt=datefmt,
            style=style,
            validate=validate,
            defaults=defaults,
        )

    def format(self, record: logging.LogRecord) -> str:
        """Serialize a log record without newlines outside JSON escaping."""

        timestamp = (
            datetime.fromtimestamp(record.created, tz=timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        extra_fields = {
            key: value
            for key, value in record.__dict__.items()
            if key not in _STANDARD_RECORD_FIELDS and key not in _RESERVED_LOG_FIELDS
        }
        redacted_extra = cast(dict[str, Any], redact_sensitive(extra_fields))
        payload: dict[str, Any] = {
            "timestamp": timestamp,
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in sorted(redacted_extra):
            payload[key] = redacted_extra[key]
        return json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            default=_json_default,
            allow_nan=False,
        )


__all__ = [
    "JsonLogFormatter",
    "MASKED_VALUE",
    "redact_sensitive",
]

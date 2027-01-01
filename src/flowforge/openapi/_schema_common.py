"""Private constants and helpers shared by schema builders and validation."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from .errors import InvalidSchemaError
from .models import _copy_json

JSON_TYPES = frozenset({"string", "integer", "number", "boolean", "array", "object", "null"})
_UNSET = object()
_PLAIN_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_DATETIME_PATTERN = re.compile(
    r"^[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
    r"[Tt](?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"
)
_DATE_PATTERN = re.compile(r"^[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])$")
_UUID_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_URI_SCHEME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*$")
_EMAIL_LOCAL_PATTERN = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+$")
_EMAIL_LABEL_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _check_nonnegative_int(value: object, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvalidSchemaError(f"{name} must be a non-negative integer", path=f"/{name}")
    return value


def _check_number(value: object, *, name: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidSchemaError(f"{name} must be a finite number", path=f"/{name}")
    if not math.isfinite(float(value)):
        raise InvalidSchemaError(f"{name} must be a finite number", path=f"/{name}")
    return value


def _copy_schema(schema: Any, *, path: str = "$") -> Any:
    if isinstance(schema, bool):
        return schema
    if not isinstance(schema, Mapping):
        raise InvalidSchemaError("schema must be an object or boolean", path=path)
    return _copy_json(dict(schema), path=path, error_type=InvalidSchemaError)


def _escape_pointer_token(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _unescape_pointer_token(token: str) -> str:
    return token.replace("~1", "/").replace("~0", "~")


def _normalize_components(components: Mapping[str, Any] | None) -> dict[str, Any]:
    if components is None:
        return {}
    if not isinstance(components, Mapping):
        raise InvalidSchemaError("components must be an object", path="/components")
    raw: Mapping[str, Any] = components
    if isinstance(raw.get("components"), Mapping):
        raw = raw["components"]
    if isinstance(raw.get("schemas"), Mapping):
        raw = raw["schemas"]
    return {str(name): schema for name, schema in raw.items()}


def _resolve_ref(reference: object, root_schema: Mapping[str, Any], registry: Mapping[str, Any]) -> Any:
    if not isinstance(reference, str) or not reference.startswith("#"):
        raise InvalidSchemaError(f"unsupported schema reference {reference!r}", path="/$ref")
    if reference == "#":
        return root_schema
    if not reference.startswith("#/"):
        raise InvalidSchemaError(f"invalid schema reference {reference!r}", path="/$ref")
    tokens = [_unescape_pointer_token(token) for token in reference[2:].split("/")]
    if any(token == "" for token in tokens):
        raise InvalidSchemaError(f"invalid schema reference {reference!r}", path="/$ref")
    current: Any
    remaining: list[str]
    if tokens[0] == "components":
        if len(tokens) < 3 or tokens[1] != "schemas":
            raise InvalidSchemaError(f"unsupported schema reference {reference!r}", path="/$ref")
        name = tokens[2]
        if name not in registry:
            raise InvalidSchemaError(f"unresolved schema reference {reference!r}", path="/$ref")
        current = registry[name]
        remaining = tokens[3:]
    else:
        current = root_schema
        remaining = tokens
    for token in remaining:
        if isinstance(current, Mapping) and token in current:
            current = current[token]
        elif isinstance(current, (list, tuple)) and token.isdigit():
            index = int(token)
            if 0 <= index < len(current):
                current = current[index]
            else:
                raise InvalidSchemaError(f"unresolved schema reference {reference!r}", path="/$ref")
        else:
            raise InvalidSchemaError(f"unresolved schema reference {reference!r}", path="/$ref")
    if not isinstance(current, (Mapping, bool)):
        raise InvalidSchemaError(
            f"schema reference {reference!r} does not point to a schema", path="/$ref"
        )
    return current


def _json_equal(left: Any, right: Any) -> bool:
    if (
        isinstance(left, (int, float)) and not isinstance(left, bool)
        and isinstance(right, (int, float)) and not isinstance(right, bool)
    ):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, Mapping):
        return left.keys() == right.keys() and all(
            _json_equal(left[key], right[key]) for key in left
        )
    return bool(left == right)


def _canonical_json(value: Any) -> Any:
    if value is None:
        return ("null",)
    if isinstance(value, bool):
        return ("boolean", value)
    if isinstance(value, (int, float)):
        return ("number", float(value))
    if isinstance(value, str):
        return ("string", value)
    if isinstance(value, (list, tuple)):
        return ("array", tuple(_canonical_json(item) for item in value))
    if isinstance(value, Mapping):
        return ("object", tuple(sorted((str(k), _canonical_json(v)) for k, v in value.items())))
    return (type(value).__name__, repr(value))


def _valid_datetime(value: str) -> bool:
    if _DATETIME_PATTERN.fullmatch(value) is None:
        return False
    normalized = value[:-1] + "+00:00" if value[-1] in "Zz" else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _valid_email(value: str) -> bool:
    if any(char.isspace() for char in value) or value.count("@") != 1:
        return False
    local, domain = value.split("@", 1)
    if not local or len(local) > 64 or local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    if _EMAIL_LOCAL_PATTERN.fullmatch(local) is None:
        return False
    labels = domain.split(".")
    if len(labels) < 2 or any(_EMAIL_LABEL_PATTERN.fullmatch(label) is None for label in labels):
        return False
    return len(domain) <= 253


def _valid_uri(value: str) -> bool:
    if not value or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    if not parsed.scheme or _URI_SCHEME_PATTERN.fullmatch(parsed.scheme) is None:
        return False
    if parsed.scheme.lower() in {"http", "https", "ftp"}:
        if not parsed.netloc:
            return False
        try:
            hostname = parsed.hostname
            _ = parsed.port
        except ValueError:
            return False
        if not hostname:
            return False
    return True


def _valid_format(value: str, format_name: str) -> bool:
    if format_name == "date-time":
        return _valid_datetime(value)
    if format_name == "date":
        return _DATE_PATTERN.fullmatch(value) is not None
    if format_name == "email":
        return _valid_email(value)
    if format_name == "uuid":
        return _UUID_PATTERN.fullmatch(value) is not None
    if format_name == "uri":
        return _valid_uri(value)
    return True

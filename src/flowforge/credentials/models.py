"""Credential types, immutable metadata, schemas, and safe reference helpers."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import CredentialResolutionError, CredentialValidationError

MASKED_VALUE = "***"
CREDENTIAL_REFERENCE_PREFIX = "credential:"
CREDENTIAL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
FIELD_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
CREDENTIAL_TOKEN_PATTERN = re.compile(r"\{\{\s*credential:([^{}]+?)\s*\}\}")
_FULL_TOKEN_PATTERN = re.compile(r"^\{\{\s*credential:([^{}]+?)\s*\}\}$")
_ANY_TOKEN_PATTERN = re.compile(r"\{\{\s*credential:[^{}]*\}\}?")
_SENSITIVE_KEY_FRAGMENTS = (
    "password", "passwd", "secret", "token", "apikey",
    "authorization", "credential", "privatekey", "accesskey",
)

MAX_CREDENTIAL_FIELDS = 64
MAX_FIELD_VALUE_LENGTH = 8192
MAX_CREDENTIAL_DESCRIPTION_LENGTH = 1024


def ensure_utc(value: datetime, *, field_name: str) -> datetime:
    """Normalize a datetime to timezone-aware UTC."""

    if not isinstance(value, datetime):
        raise CredentialValidationError(
            f"{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _format_utc(value: datetime | None) -> str | None:
    return None if value is None else ensure_utc(value, field_name="timestamp").isoformat(
        timespec="microseconds"
    )


def _is_int(value: object, *, minimum: int = 0) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


class CredentialType(StrEnum):
    """Supported credential field schemas."""

    API_KEY = "api_key"
    BASIC_AUTH = "basic_auth"
    OAUTH2_CLIENT = "oauth2_client"
    CUSTOM = "custom"


@dataclass(frozen=True, slots=True)
class CredentialFieldSchema:
    """Validation rules for one credential field."""

    name: str
    required: bool = True
    secret: bool = False
    min_length: int = 1
    max_length: int = MAX_FIELD_VALUE_LENGTH
    pattern: str | None = None

    def __post_init__(self) -> None:
        if FIELD_NAME_PATTERN.fullmatch(self.name) is None:
            raise CredentialValidationError(
                "Credential schema field name is invalid", details={"field": "name"}
            )
        if not isinstance(self.required, bool) or not isinstance(self.secret, bool):
            raise CredentialValidationError(
                "Credential schema required/secret flags must be booleans",
                details={"field": self.name},
            )
        if not _is_int(self.min_length) or not _is_int(self.max_length):
            raise CredentialValidationError(
                "Credential schema lengths must be non-negative integers",
                details={"field": self.name},
            )
        if self.min_length > self.max_length:
            raise CredentialValidationError(
                "Credential schema min_length must not exceed max_length",
                details={"field": self.name},
            )
        if self.pattern is not None:
            if not isinstance(self.pattern, str):
                raise CredentialValidationError(
                    "Credential schema pattern must be a string",
                    details={"field": self.name},
                )
            try:
                re.compile(self.pattern)
            except re.error:
                raise CredentialValidationError(
                    "Credential schema pattern is invalid", details={"field": self.name}
                ) from None


def _schema(**fields: CredentialFieldSchema) -> Mapping[str, CredentialFieldSchema]:
    return MappingProxyType(fields)


def _field(name: str, **options: Any) -> CredentialFieldSchema:
    return CredentialFieldSchema(name, **options)


CREDENTIAL_SCHEMAS: Mapping[CredentialType, Mapping[str, CredentialFieldSchema]] = (
    MappingProxyType(
        {
            CredentialType.API_KEY: _schema(
                api_key=_field("api_key", secret=True),
                header_name=_field(
                    "header_name", required=False, max_length=128,
                    pattern=r"^[A-Za-z0-9-]+$",
                ),
                header_prefix=_field(
                    "header_prefix", required=False, min_length=0, max_length=64
                ),
                query_param=_field(
                    "query_param", required=False, max_length=64,
                    pattern=r"^[A-Za-z_][A-Za-z0-9_-]*$",
                ),
            ),
            CredentialType.BASIC_AUTH: _schema(
                username=_field("username", max_length=256),
                password=_field("password", secret=True),
            ),
            CredentialType.OAUTH2_CLIENT: _schema(
                client_id=_field("client_id", max_length=512),
                client_secret=_field("client_secret", secret=True),
                token_url=_field(
                    "token_url", required=False, max_length=2048,
                    pattern=r"^https?://[^/@\s]+(?:[/?#][^\s]*)?$",
                ),
                scope=_field(
                    "scope", required=False, min_length=0, max_length=2048
                ),
                audience=_field("audience", required=False, max_length=512),
                access_token=_field("access_token", required=False, secret=True),
                refresh_token=_field("refresh_token", required=False, secret=True),
            ),
            CredentialType.CUSTOM: MappingProxyType({}),
        }
    )
)


@dataclass(frozen=True, slots=True)
class CredentialVersion:
    """Safe metadata for one stored credential version (never field values)."""

    version: int
    created_at: datetime
    field_names: tuple[str, ...]
    expires_at: datetime | None = None
    retired_at: datetime | None = None

    def __post_init__(self) -> None:
        if not _is_int(self.version, minimum=1):
            raise CredentialValidationError(
                "CredentialVersion.version must be a positive integer",
                details={"field": "version"},
            )
        object.__setattr__(
            self, "created_at",
            ensure_utc(self.created_at, field_name="CredentialVersion.created_at"),
        )
        for field_name in ("expires_at", "retired_at"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(
                    self, field_name,
                    ensure_utc(value, field_name=f"CredentialVersion.{field_name}"),
                )
        names = tuple(self.field_names)
        if any(
            not isinstance(name, str) or FIELD_NAME_PATTERN.fullmatch(name) is None
            for name in names
        ):
            raise CredentialValidationError(
                "CredentialVersion.field_names contains an invalid field name",
                details={"field": "field_names"},
            )
        object.__setattr__(self, "field_names", tuple(sorted(set(names))))

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "created_at": _format_utc(self.created_at),
            "field_names": list(self.field_names),
            "expires_at": _format_utc(self.expires_at),
            "retired_at": _format_utc(self.retired_at),
        }


@dataclass(frozen=True, slots=True)
class CredentialRecord:
    """Immutable public metadata; secret values live only in the vault."""

    name: str
    credential_type: CredentialType
    created_at: datetime
    updated_at: datetime
    current_version: int
    versions: tuple[CredentialVersion, ...]
    previous_version: int | None = None
    rotation_grace_until: datetime | None = None
    description: str = ""
    revision: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", validate_credential_name(self.name))
        object.__setattr__(self, "credential_type", coerce_credential_type(self.credential_type))
        object.__setattr__(
            self, "created_at",
            ensure_utc(self.created_at, field_name="CredentialRecord.created_at"),
        )
        object.__setattr__(
            self, "updated_at",
            ensure_utc(self.updated_at, field_name="CredentialRecord.updated_at"),
        )
        if not _is_int(self.current_version, minimum=1):
            raise CredentialValidationError(
                "CredentialRecord.current_version must be a positive integer",
                details={"field": "current_version"},
            )
        versions = tuple(self.versions)
        if not versions or any(not isinstance(item, CredentialVersion) for item in versions):
            raise CredentialValidationError(
                "CredentialRecord.versions must contain CredentialVersion values",
                details={"field": "versions"},
            )
        numbers = {item.version for item in versions}
        if len(numbers) != len(versions) or self.current_version not in numbers:
            raise CredentialValidationError(
                "CredentialRecord versions are inconsistent",
                details={"field": "versions"},
            )
        if self.previous_version is not None and (
            not _is_int(self.previous_version, minimum=1)
            or self.previous_version not in numbers
            or self.previous_version == self.current_version
        ):
            raise CredentialValidationError(
                "CredentialRecord.previous_version is invalid",
                details={"field": "previous_version"},
            )
        if self.rotation_grace_until is not None:
            object.__setattr__(
                self, "rotation_grace_until",
                ensure_utc(
                    self.rotation_grace_until,
                    field_name="CredentialRecord.rotation_grace_until",
                ),
            )
        if (
            not isinstance(self.description, str)
            or len(self.description) > MAX_CREDENTIAL_DESCRIPTION_LENGTH
            or "\x00" in self.description
        ):
            raise CredentialValidationError(
                "CredentialRecord.description must be a bounded string without NUL bytes",
                details={"field": "description"},
            )
        if not _is_int(self.revision):
            raise CredentialValidationError(
                "CredentialRecord.revision must be a non-negative integer",
                details={"field": "revision"},
            )
        object.__setattr__(
            self, "versions", tuple(sorted(versions, key=lambda item: item.version))
        )

    @property
    def active_version(self) -> CredentialVersion:
        for item in self.versions:
            if item.version == self.current_version:
                return item
        raise CredentialValidationError(
            "CredentialRecord has no active version",
            details={"field": "current_version"},
        )

    @property
    def expires_at(self) -> datetime | None:
        return self.active_version.expires_at

    def version_metadata(self, version: int) -> CredentialVersion | None:
        return next((item for item in self.versions if item.version == version), None)

    def is_expired(self, now: datetime) -> bool:
        expires_at = self.expires_at
        return expires_at is not None and ensure_utc(now, field_name="now") >= expires_at

    def rotation_active(self, now: datetime) -> bool:
        if self.previous_version is None or self.rotation_grace_until is None:
            return False
        previous = self.version_metadata(self.previous_version)
        return (
            previous is not None
            and previous.retired_at is None
            and ensure_utc(now, field_name="now") < self.rotation_grace_until
        )

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-compatible metadata with no secret material."""

        return {
            "name": self.name,
            "credential_type": self.credential_type.value,
            "description": self.description,
            "current_version": self.current_version,
            "previous_version": self.previous_version,
            "rotation_grace_until": _format_utc(self.rotation_grace_until),
            "expires_at": _format_utc(self.expires_at),
            "created_at": _format_utc(self.created_at),
            "updated_at": _format_utc(self.updated_at),
            "field_names": list(self.active_version.field_names),
            "versions": [item.to_dict() for item in self.versions],
            "revision": self.revision,
        }


@dataclass(frozen=True, slots=True, eq=False)
class ResolvedCredential(Mapping[str, str]):
    """Resolved field values whose repr is always redacted."""

    name: str
    credential_type: CredentialType
    version: int
    fields: Mapping[str, str] = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.fields, Mapping):
            raise CredentialValidationError(
                "ResolvedCredential.fields must be a mapping",
                details={"field": "fields"},
            )
        frozen: dict[str, str] = {}
        for key, value in self.fields.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise CredentialValidationError(
                    "ResolvedCredential fields must map strings to strings",
                    details={"field": "fields"},
                )
            frozen[key] = value
        object.__setattr__(self, "fields", MappingProxyType(frozen))

    def __getitem__(self, key: str) -> str:
        return self.fields[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.fields)

    def __len__(self) -> int:
        return len(self.fields)

    def to_mapping(self) -> dict[str, str]:
        """Return an explicit mutable copy of the plaintext field values."""

        return dict(self.fields)

    def __repr__(self) -> str:
        return (
            f"ResolvedCredential(name={self.name!r}, "
            f"credential_type={self.credential_type.value!r}, "
            f"version={self.version!r}, fields={tuple(self.fields)!r})"
        )


def validate_credential_name(name: object) -> str:
    """Validate a credential name suitable for vault keys and references."""

    if (
        not isinstance(name, str)
        or CREDENTIAL_NAME_PATTERN.fullmatch(name) is None
        or name.endswith(".")
        or ".." in name
    ):
        raise CredentialValidationError(
            "Credential name must match the supported identifier pattern",
            details={
                "field": "name",
                "value_type": type(name).__name__,
                "pattern": CREDENTIAL_NAME_PATTERN.pattern,
            },
        )
    return name


def coerce_credential_type(value: CredentialType | str) -> CredentialType:
    """Normalize a credential type enum or string."""

    if isinstance(value, CredentialType):
        return value
    if isinstance(value, str):
        try:
            return CredentialType(value)
        except ValueError:
            pass
    raise CredentialValidationError(
        "Credential type must be one of: api_key, basic_auth, oauth2_client, custom",
        details={"field": "credential_type", "value_type": type(value).__name__},
    )


def validate_custom_schema(
    schema: Mapping[str, CredentialFieldSchema],
) -> Mapping[str, CredentialFieldSchema]:
    """Validate and freeze a caller-supplied schema for custom credentials."""

    if not isinstance(schema, Mapping):
        raise CredentialValidationError(
            "Custom credential schema must be a mapping",
            details={"field": "custom_schema", "value_type": type(schema).__name__},
        )
    normalized: dict[str, CredentialFieldSchema] = {}
    for name, item in schema.items():
        if (
            not isinstance(name, str)
            or FIELD_NAME_PATTERN.fullmatch(name) is None
            or not isinstance(item, CredentialFieldSchema)
            or item.name != name
        ):
            raise CredentialValidationError(
                "Custom credential schema is invalid", details={"field": "custom_schema"}
            )
        normalized[name] = item
    return MappingProxyType(normalized)


def _validate_field_value(name: str, value: object, schema: CredentialFieldSchema) -> str:
    if not isinstance(value, str):
        raise CredentialValidationError(
            f"Credential field {name!r} must be a string",
            details={"field": name, "value_type": type(value).__name__},
        )
    if len(value) > schema.max_length:
        raise CredentialValidationError(
            f"Credential field {name!r} exceeds the maximum length",
            details={"field": name, "reason": "too_long", "max_length": schema.max_length},
        )
    if len(value) < schema.min_length:
        raise CredentialValidationError(
            f"Credential field {name!r} is shorter than the minimum length",
            details={"field": name, "reason": "too_short", "min_length": schema.min_length},
        )
    if schema.pattern is not None and re.fullmatch(schema.pattern, value) is None:
        raise CredentialValidationError(
            f"Credential field {name!r} does not match the required pattern",
            details={"field": name, "reason": "pattern_mismatch"},
        )
    return value


def validate_credential_fields(
    credential_type: CredentialType | str,
    fields: Mapping[str, str],
    *,
    custom_schema: Mapping[str, CredentialFieldSchema] | None = None,
) -> dict[str, str]:
    """Validate field names and values without ever echoing secret values."""

    normalized_type = coerce_credential_type(credential_type)
    if not isinstance(fields, Mapping):
        raise CredentialValidationError(
            "Credential fields must be a mapping",
            details={"field": "fields", "value_type": type(fields).__name__},
        )
    if len(fields) > MAX_CREDENTIAL_FIELDS:
        raise CredentialValidationError(
            "Credential contains too many fields",
            details={"field": "fields", "max_fields": MAX_CREDENTIAL_FIELDS},
        )
    for key in fields:
        if not isinstance(key, str) or FIELD_NAME_PATTERN.fullmatch(key) is None:
            raise CredentialValidationError(
                "Credential field names must match the supported identifier pattern",
                details={"field": "fields", "key_type": type(key).__name__},
            )
    if normalized_type is CredentialType.CUSTOM:
        if not fields:
            raise CredentialValidationError(
                "Custom credentials require at least one field",
                details={"field": "fields", "reason": "custom_fields_required"},
            )
        schema = (
            validate_custom_schema(custom_schema)
            if custom_schema is not None
            else {key: _field(key) for key in fields}
        )
    else:
        schema = CREDENTIAL_SCHEMAS[normalized_type]
    for name in fields:
        if name not in schema:
            raise CredentialValidationError(
                f"Unknown credential field {name!r}",
                details={"field": name, "reason": "unknown_field"},
            )
    result: dict[str, str] = {}
    for name, field_schema in schema.items():
        if name not in fields:
            if field_schema.required:
                raise CredentialValidationError(
                    f"Missing required credential field {name!r}",
                    details={"field": name, "reason": "missing_required_field"},
                )
            continue
        result[name] = _validate_field_value(name, fields[name], field_schema)
    return result


def parse_credential_reference(reference: object) -> tuple[str, str]:
    """Parse ``{{credential:name.field}}`` into ``(name, field)`` safely."""

    if not isinstance(reference, str) or len(reference) > 512:
        raise CredentialResolutionError(reason="invalid_reference")
    normalized = reference.strip()
    if not normalized:
        raise CredentialResolutionError(reason="invalid_reference")
    match = _FULL_TOKEN_PATTERN.fullmatch(normalized)
    if match is not None:
        target = match.group(1).strip()
    elif normalized.startswith("{{"):
        raise CredentialResolutionError(reason="invalid_reference")
    elif normalized.startswith(CREDENTIAL_REFERENCE_PREFIX):
        target = normalized[len(CREDENTIAL_REFERENCE_PREFIX) :].strip()
    else:
        target = normalized
    name, separator, field_name = target.rpartition(".")
    if (
        not separator
        or CREDENTIAL_NAME_PATTERN.fullmatch(name) is None
        or name.endswith(".")
        or ".." in name
        or FIELD_NAME_PATTERN.fullmatch(field_name) is None
    ):
        raise CredentialResolutionError(reason="invalid_reference")
    return name, field_name


def _is_sensitive_key(key: object) -> bool:
    compact = "".join(char for char in str(key).lower() if char.isalnum())
    return any(fragment in compact for fragment in _SENSITIVE_KEY_FRAGMENTS)


def _prepare_secrets(secrets: Iterable[str]) -> tuple[str, ...]:
    candidates = (secrets,) if isinstance(secrets, str) else secrets
    values = {value for value in candidates if isinstance(value, str) and value}
    return tuple(sorted(values, key=len, reverse=True))


def mask_credential_references(value: Any) -> Any:
    """Return a structural copy with credential template tokens masked."""

    if isinstance(value, str):
        return _ANY_TOKEN_PATTERN.sub(MASKED_VALUE, value)
    if isinstance(value, Mapping):
        return {key: mask_credential_references(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [mask_credential_references(item) for item in value]
    return value


def redact_credential_values(
    value: Any,
    secrets: Iterable[str] = (),
    *,
    mask_references: bool = True,
    _active: set[int] | None = None,
) -> Any:
    """Mask sensitive keys, credential references, and known secret strings."""

    prepared = _prepare_secrets(secrets)
    active = set() if _active is None else _active
    if isinstance(value, ResolvedCredential):
        return {key: MASKED_VALUE for key in value}
    if isinstance(value, Mapping):
        if id(value) in active:
            return "<circular>"
        active.add(id(value))
        try:
            return {
                key: (
                    MASKED_VALUE
                    if _is_sensitive_key(key)
                    else redact_credential_values(
                        item, prepared, mask_references=mask_references, _active=active
                    )
                )
                for key, item in value.items()
            }
        finally:
            active.remove(id(value))
    if isinstance(value, str):
        rendered = (
            _ANY_TOKEN_PATTERN.sub(MASKED_VALUE, value)
            if mask_references
            else value
        )
        for secret in prepared:
            rendered = rendered.replace(secret, MASKED_VALUE)
        return rendered
    if isinstance(value, (list, tuple, set, frozenset)):
        if id(value) in active:
            return "<circular>"
        active.add(id(value))
        try:
            return [
                redact_credential_values(
                    item, prepared, mask_references=mask_references, _active=active
                )
                for item in value
            ]
        finally:
            active.remove(id(value))
    return value


def credential_schema(
    credential_type: CredentialType | str,
    *,
    custom_schema: Mapping[str, CredentialFieldSchema] | None = None,
) -> Mapping[str, CredentialFieldSchema]:
    """Return the schema for a credential type, or an empty custom schema."""

    normalized = coerce_credential_type(credential_type)
    if normalized is CredentialType.CUSTOM:
        return (
            MappingProxyType({})
            if custom_schema is None
            else validate_custom_schema(custom_schema)
        )
    return CREDENTIAL_SCHEMAS[normalized]


__all__ = [
    "CREDENTIAL_NAME_PATTERN",
    "CREDENTIAL_REFERENCE_PREFIX",
    "CREDENTIAL_SCHEMAS",
    "CREDENTIAL_TOKEN_PATTERN",
    "FIELD_NAME_PATTERN",
    "MASKED_VALUE",
    "MAX_CREDENTIAL_DESCRIPTION_LENGTH",
    "MAX_CREDENTIAL_FIELDS",
    "MAX_FIELD_VALUE_LENGTH",
    "CredentialFieldSchema",
    "CredentialRecord",
    "CredentialType",
    "CredentialVersion",
    "ResolvedCredential",
    "coerce_credential_type",
    "credential_schema",
    "ensure_utc",
    "mask_credential_references",
    "parse_credential_reference",
    "redact_credential_values",
    "validate_credential_fields",
    "validate_credential_name",
    "validate_custom_schema",
]

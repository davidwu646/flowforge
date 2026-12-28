"""Immutable authentication models, scope rules, and API-key metadata."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from ..domain.errors import ValidationError
from .errors import (
    InsufficientScopeError,
    PrincipalDisabledError,
    ScopeValidationError,
)

API_KEY_PREFIX = "ffk_"
API_KEY_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
MAX_SCOPE_LENGTH = 128
SCOPE_PATTERN = re.compile(
    r"^[a-z][a-z0-9]*(?:[_-][a-z0-9]+)*"
    r"(?::\*|(?::[a-z][a-z0-9]*(?:[_-][a-z0-9]+)*)+)$"
)
WILDCARD_SCOPE = "*"

DEFAULT_PBKDF2_ITERATIONS = 210_000
DIGEST_PBKDF2_SHA256 = "pbkdf2_sha256"
SUPPORTED_DIGEST_ALGORITHMS = frozenset({DIGEST_PBKDF2_SHA256})


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


def ensure_utc(value: datetime, *, field_name: str) -> datetime:
    """Validate a datetime and normalize it to UTC."""

    if not isinstance(value, datetime):
        raise ValidationError(
            f"{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_utc(value: datetime | None) -> str | None:
    """Format an optional timestamp in stable UTC ISO-8601 form."""

    if value is None:
        return None
    return ensure_utc(value, field_name="timestamp").isoformat(timespec="microseconds")


def _required_text(value: object, *, field_name: str, model: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(
            f"{model}.{field_name} must be a non-empty string",
            details={
                "model": model,
                "field": field_name,
                "value_type": type(value).__name__,
            },
        )
    return value


def validate_scope(scope: object) -> str:
    """Validate and return one canonical scope name.

    Valid examples are ``workflows:read``, ``workflows:*``, and the global
    wildcard ``*``. Never grant anything implicitly for an empty scope set.
    """

    if not isinstance(scope, str):
        raise ScopeValidationError(
            "Scope must be a string",
            details={"value_type": type(scope).__name__},
        )
    if scope != WILDCARD_SCOPE and SCOPE_PATTERN.fullmatch(scope) is None:
        raise ScopeValidationError(
            f"Invalid scope {scope!r}",
            details={"scope": scope, "pattern": SCOPE_PATTERN.pattern},
        )
    if len(scope) > MAX_SCOPE_LENGTH:
        raise ScopeValidationError(
            f"Scope must be at most {MAX_SCOPE_LENGTH} characters",
            details={"max_length": MAX_SCOPE_LENGTH},
        )
    return scope


def normalize_scopes(scopes: object) -> frozenset[str]:
    """Validate an iterable of scopes and return an immutable set."""

    if isinstance(scopes, (str, bytes, bytearray)) or not isinstance(scopes, Iterable):
        raise ScopeValidationError(
            "Scopes must be an iterable of scope strings",
            details={"value_type": type(scopes).__name__},
        )
    normalized: set[str] = set()
    for scope in scopes:
        normalized.add(validate_scope(scope))
    return frozenset(normalized)


def scope_satisfies(granted_scope: str, required_scope: str) -> bool:
    """Return whether a granted scope covers a required scope.

    Matching is exact, via a resource wildcard such as ``workflows:*``, or via
    the global wildcard ``*``. Unrecognized forms are denied by default.
    """

    granted = validate_scope(granted_scope)
    required = validate_scope(required_scope)
    if granted == WILDCARD_SCOPE or granted == required:
        return True
    if granted.endswith(":*"):
        return required.startswith(granted[:-1])
    return False


def scopes_covered_by(
    granted_scopes: Iterable[str],
    requested_scopes: Iterable[str],
) -> bool:
    """Return whether every requested scope is covered by granted scopes."""

    granted = normalize_scopes(granted_scopes)
    requested = normalize_scopes(requested_scopes)
    return all(
        any(scope_satisfies(scope, required) for scope in granted)
        for required in requested
    )


def intersect_scopes(
    granted_scopes: Iterable[str],
    requested_scopes: Iterable[str],
) -> frozenset[str]:
    """Return the effective scopes under both sets of scope constraints."""

    granted = normalize_scopes(granted_scopes)
    requested = normalize_scopes(requested_scopes)
    effective: set[str] = set()
    for required in requested:
        if required == WILDCARD_SCOPE:
            effective.update(granted)
        elif required.endswith(":*"):
            prefix = required[:-1]
            if any(scope_satisfies(scope, required) for scope in granted):
                effective.add(required)
            effective.update(
                scope
                for scope in granted
                if scope != WILDCARD_SCOPE and scope.startswith(prefix)
            )
        elif any(scope_satisfies(scope, required) for scope in granted):
            effective.add(required)
    return frozenset(effective)


@dataclass(frozen=True, slots=True)
class Principal:
    """An authenticated subject with an immutable set of granted scopes."""

    principal_id: str
    name: str
    scopes: frozenset[str] = field(default_factory=frozenset)
    enabled: bool = True
    created_at: datetime | None = None
    disabled_at: datetime | None = None

    def __post_init__(self) -> None:
        _required_text(self.principal_id, field_name="principal_id", model="Principal")
        _required_text(self.name, field_name="name", model="Principal")
        object.__setattr__(self, "scopes", normalize_scopes(self.scopes))
        if not isinstance(self.enabled, bool):
            raise ValidationError(
                "Principal.enabled must be a boolean",
                details={"field": "enabled", "value_type": type(self.enabled).__name__},
            )
        if self.created_at is not None:
            object.__setattr__(
                self,
                "created_at",
                ensure_utc(self.created_at, field_name="Principal.created_at"),
            )
        if self.disabled_at is not None:
            object.__setattr__(
                self,
                "disabled_at",
                ensure_utc(self.disabled_at, field_name="Principal.disabled_at"),
            )

    def has_scope(self, required_scope: str) -> bool:
        """Return whether this principal currently holds the required scope."""

        required = validate_scope(required_scope)
        if not self.enabled:
            return False
        return any(scope_satisfies(granted, required) for granted in self.scopes)

    def require_scope(self, required_scope: str) -> None:
        """Raise when this principal is disabled or lacks the required scope."""

        required = validate_scope(required_scope)
        if not self.enabled:
            raise PrincipalDisabledError(self.principal_id)
        if not any(scope_satisfies(granted, required) for granted in self.scopes):
            raise InsufficientScopeError(required)

    def with_scopes(self, scopes: Iterable[str]) -> Principal:
        """Return a copy with a narrowed or replacement immutable scope set."""

        return replace(self, scopes=normalize_scopes(scopes))


@dataclass(frozen=True, slots=True)
class ApiKeyMetadata:
    """Safe API-key metadata that excludes every secret and hash component."""

    key_id: str
    principal_id: str
    name: str
    scopes: frozenset[str] = field(default_factory=frozenset)
    enabled: bool = True
    created_at: datetime = field(default_factory=utc_now)
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.key_id, str)
            or API_KEY_ID_PATTERN.fullmatch(self.key_id) is None
        ):
            raise ValidationError(
                "ApiKeyMetadata.key_id is invalid",
                details={"field": "key_id"},
            )
        _required_text(
            self.principal_id,
            field_name="principal_id",
            model="ApiKeyMetadata",
        )
        _required_text(self.name, field_name="name", model="ApiKeyMetadata")
        object.__setattr__(self, "scopes", normalize_scopes(self.scopes))
        if not isinstance(self.enabled, bool):
            raise ValidationError(
                "ApiKeyMetadata.enabled must be a boolean",
                details={"field": "enabled", "value_type": type(self.enabled).__name__},
            )
        object.__setattr__(
            self,
            "created_at",
            ensure_utc(self.created_at, field_name="ApiKeyMetadata.created_at"),
        )
        for field_name in ("expires_at", "last_used_at", "revoked_at"):
            raw_value = getattr(self, field_name)
            if raw_value is not None:
                object.__setattr__(
                    self,
                    field_name,
                    ensure_utc(raw_value, field_name=f"ApiKeyMetadata.{field_name}"),
                )

    @property
    def revoked(self) -> bool:
        """Return whether the key has been revoked."""

        return self.revoked_at is not None

    def is_expired(self, now: datetime | None = None) -> bool:
        """Return whether the key is expired at ``now`` (inclusive)."""

        if self.expires_at is None:
            return False
        current = utc_now() if now is None else ensure_utc(now, field_name="now")
        return current >= self.expires_at

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-compatible metadata without any secret material."""

        return {
            "key_id": self.key_id,
            "principal_id": self.principal_id,
            "name": self.name,
            "scopes": sorted(self.scopes),
            "enabled": self.enabled,
            "revoked": self.revoked,
            "created_at": format_utc(self.created_at),
            "expires_at": format_utc(self.expires_at),
            "last_used_at": format_utc(self.last_used_at),
            "revoked_at": format_utc(self.revoked_at),
        }


@dataclass(frozen=True, slots=True)
class ApiKeyRecord:
    """Stored API-key record containing only a salted password digest.

    The plaintext API key is never stored on this record. ``secret_digest`` and
    ``secret_salt`` are excluded from ``repr`` and from all public metadata
    conversions. PBKDF2-HMAC-SHA256 was chosen over a plain digest so that a
    storage leak still imposes a substantial offline-guessing cost; each key
    uses an independent random salt, so identical secrets would not collide.
    """

    key_id: str
    principal_id: str
    name: str
    scopes: frozenset[str]
    created_at: datetime
    secret_digest: bytes = field(repr=False)
    secret_salt: bytes = field(repr=False)
    digest_algorithm: str = DIGEST_PBKDF2_SHA256
    digest_iterations: int = DEFAULT_PBKDF2_ITERATIONS
    enabled: bool = True
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.key_id, str)
            or API_KEY_ID_PATTERN.fullmatch(self.key_id) is None
        ):
            raise ValidationError(
                "ApiKeyRecord.key_id is invalid",
                details={"field": "key_id"},
            )
        _required_text(
            self.principal_id,
            field_name="principal_id",
            model="ApiKeyRecord",
        )
        _required_text(self.name, field_name="name", model="ApiKeyRecord")
        object.__setattr__(self, "scopes", normalize_scopes(self.scopes))
        if not isinstance(self.enabled, bool):
            raise ValidationError(
                "ApiKeyRecord.enabled must be a boolean",
                details={"field": "enabled", "value_type": type(self.enabled).__name__},
            )
        if self.digest_algorithm not in SUPPORTED_DIGEST_ALGORITHMS:
            raise ValidationError(
                f"Unsupported API-key digest algorithm {self.digest_algorithm!r}",
                details={"field": "digest_algorithm"},
            )
        if (
            isinstance(self.digest_iterations, bool)
            or not isinstance(self.digest_iterations, int)
            or self.digest_iterations < 1
        ):
            raise ValidationError(
                "ApiKeyRecord.digest_iterations must be a positive integer",
                details={"field": "digest_iterations"},
            )
        if not isinstance(self.secret_digest, bytes) or len(self.secret_digest) < 16:
            raise ValidationError(
                "ApiKeyRecord.secret_digest must be at least 16 bytes",
                details={"field": "secret_digest"},
            )
        if not isinstance(self.secret_salt, bytes) or len(self.secret_salt) < 16:
            raise ValidationError(
                "ApiKeyRecord.secret_salt must be at least 16 bytes",
                details={"field": "secret_salt"},
            )
        object.__setattr__(
            self,
            "created_at",
            ensure_utc(self.created_at, field_name="ApiKeyRecord.created_at"),
        )
        for field_name in ("expires_at", "last_used_at", "revoked_at"):
            raw_value = getattr(self, field_name)
            if raw_value is not None:
                object.__setattr__(
                    self,
                    field_name,
                    ensure_utc(raw_value, field_name=f"ApiKeyRecord.{field_name}"),
                )

    @property
    def revoked(self) -> bool:
        """Return whether the key has been revoked."""

        return self.revoked_at is not None

    def is_expired(self, now: datetime) -> bool:
        """Return whether the key is expired at ``now`` (inclusive)."""

        if self.expires_at is None:
            return False
        current = ensure_utc(now, field_name="now")
        return current >= self.expires_at

    def to_metadata(self) -> ApiKeyMetadata:
        """Create public metadata without secret, salt, or digest fields."""

        return ApiKeyMetadata(
            key_id=self.key_id,
            principal_id=self.principal_id,
            name=self.name,
            scopes=self.scopes,
            enabled=self.enabled,
            created_at=self.created_at,
            expires_at=self.expires_at,
            last_used_at=self.last_used_at,
            revoked_at=self.revoked_at,
        )


@dataclass(frozen=True, slots=True)
class CreatedApiKey:
    """One-time result of key creation containing the only plaintext copy."""

    key_id: str
    metadata: ApiKeyMetadata
    api_key: str = field(repr=False)

    @property
    def plaintext(self) -> str:
        """Alias for the one-time plaintext API key."""

        return self.api_key

    @property
    def key(self) -> str:
        """Alias for the one-time plaintext API key."""

        return self.api_key


__all__ = [
    "API_KEY_ID_PATTERN",
    "API_KEY_PREFIX",
    "DEFAULT_PBKDF2_ITERATIONS",
    "DIGEST_PBKDF2_SHA256",
    "MAX_SCOPE_LENGTH",
    "SCOPE_PATTERN",
    "SUPPORTED_DIGEST_ALGORITHMS",
    "WILDCARD_SCOPE",
    "ApiKeyMetadata",
    "ApiKeyRecord",
    "CreatedApiKey",
    "Principal",
    "ensure_utc",
    "format_utc",
    "intersect_scopes",
    "normalize_scopes",
    "scope_satisfies",
    "scopes_covered_by",
    "utc_now",
    "validate_scope",
]

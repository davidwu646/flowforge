"""API-key generation, slow hashing, verification, and in-memory storage."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import string
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from threading import RLock

from ..domain.errors import ValidationError
from .errors import (
    ApiKeyExpiredError,
    ApiKeyNotFoundError,
    ApiKeyRevokedError,
    InvalidApiKeyError,
    PrincipalDisabledError,
    PrincipalNotFoundError,
    ScopeValidationError,
)
from .models import (
    API_KEY_ID_PATTERN,
    API_KEY_PREFIX,
    DEFAULT_PBKDF2_ITERATIONS,
    DIGEST_PBKDF2_SHA256,
    ApiKeyMetadata,
    ApiKeyRecord,
    CreatedApiKey,
    Principal,
    ensure_utc,
    intersect_scopes,
    normalize_scopes,
    scopes_covered_by,
    utc_now,
)

DEFAULT_SALT_BYTES = 16
DEFAULT_DIGEST_BYTES = 32
DEFAULT_SECRET_BYTES = 32
DEFAULT_KEY_ID_BYTES = 12
MIN_SECRET_LENGTH = 32
MAX_API_KEY_LENGTH = 512

_SECRET_ALPHABET = frozenset(string.ascii_letters + string.digits + "-_")
_DUMMY_SALT = b"flowforge-dummy!"


def _validate_secret(secret: object) -> str:
    if (
        not isinstance(secret, str)
        or len(secret) < MIN_SECRET_LENGTH
        or len(secret) > MAX_API_KEY_LENGTH
        or any(character not in _SECRET_ALPHABET for character in secret)
    ):
        raise InvalidApiKeyError()
    return secret


@dataclass(frozen=True, slots=True)
class ParsedApiKey:
    """Validated API-key components with the secret excluded from ``repr``."""

    key_id: str
    secret: str = field(repr=False)


def parse_api_key(api_key: object) -> ParsedApiKey:
    """Parse ``ffk_<key_id>.<secret>`` and fail safely on malformed input.

    The raised error never contains the supplied credential or any fragment of
    it. All malformed forms share the same public error reason.
    """

    if (
        not isinstance(api_key, str)
        or len(api_key) > MAX_API_KEY_LENGTH
        or not api_key.startswith(API_KEY_PREFIX)
    ):
        raise InvalidApiKeyError()
    key_id, separator, secret = api_key[len(API_KEY_PREFIX) :].partition(".")
    if (
        not separator
        or API_KEY_ID_PATTERN.fullmatch(key_id) is None
        or not secret
    ):
        raise InvalidApiKeyError()
    return ParsedApiKey(key_id=key_id, secret=_validate_secret(secret))


@dataclass(frozen=True, slots=True)
class ApiKeyHasher:
    """Salt-and-hash API-key secrets with PBKDF2-HMAC-SHA256.

    PBKDF2 is used instead of storing a plain digest because API-key secrets
    are bearer credentials; a slow, uniquely salted KDF makes a copied store
    significantly more expensive to attack offline. Verification still uses
    ``hmac.compare_digest`` for constant-time comparison of derived bytes.
    """

    iterations: int = DEFAULT_PBKDF2_ITERATIONS
    salt_bytes: int = DEFAULT_SALT_BYTES
    digest_bytes: int = DEFAULT_DIGEST_BYTES

    def __post_init__(self) -> None:
        for field_name, minimum in (
            ("iterations", 100_000),
            ("salt_bytes", 16),
            ("digest_bytes", 16),
        ):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ValidationError(
                    f"ApiKeyHasher.{field_name} must be an integer >= {minimum}",
                    details={"field": field_name, "value": repr(value)},
                )

    def hash_secret(self, secret: str) -> tuple[bytes, bytes]:
        """Return ``(digest, salt)`` for a validated plaintext secret."""

        _validate_secret(secret)
        salt = secrets.token_bytes(self.salt_bytes)
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            secret.encode("utf-8"),
            salt,
            self.iterations,
            dklen=self.digest_bytes,
        )
        return digest, salt

    def verify_secret(self, secret: str, record: ApiKeyRecord) -> bool:
        """Verify a secret against a stored record without short-circuiting."""

        try:
            normalized = _validate_secret(secret)
        except InvalidApiKeyError:
            self._dummy_work()
            return False
        encoded = normalized.encode("utf-8")
        if record.digest_algorithm != DIGEST_PBKDF2_SHA256:
            self._dummy_work()
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256",
            encoded,
            record.secret_salt,
            record.digest_iterations,
            dklen=len(record.secret_digest),
        )
        return hmac.compare_digest(actual, record.secret_digest)

    def dummy_verify(self) -> None:
        """Perform equivalent KDF work for unknown or malformed key IDs."""

        self._dummy_work()

    def _dummy_work(self) -> None:
        derived = hashlib.pbkdf2_hmac(
            "sha256",
            b"invalid",
            _DUMMY_SALT,
            self.iterations,
            dklen=self.digest_bytes,
        )
        hmac.compare_digest(derived, b"\x00" * len(derived))


class InMemoryApiKeyStore:
    """Thread-safe in-memory API-key store and authentication service.

    Only salted PBKDF2 digests are retained. Plaintext keys are returned once
    by :meth:`create_api_key`; metadata queries never expose the secret, salt,
    or digest. All mutable state is guarded by a re-entrant lock.
    """

    def __init__(
        self,
        *,
        hasher: ApiKeyHasher | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if hasher is not None and not isinstance(hasher, ApiKeyHasher):
            raise TypeError("hasher must be an ApiKeyHasher or None")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable or None")
        self._hasher = ApiKeyHasher() if hasher is None else hasher
        self._clock: Callable[[], datetime] = utc_now if clock is None else clock
        self._lock = RLock()
        self._principals: dict[str, Principal] = {}
        self._records: dict[str, ApiKeyRecord] = {}
        self._reserved_key_ids: set[str] = set()

    def _now(self) -> datetime:
        return ensure_utc(self._clock(), field_name="clock")

    @staticmethod
    def _validate_key_name(name: object) -> str:
        if not isinstance(name, str) or not name.strip():
            raise ValidationError(
                "API key name must be a non-empty string",
                details={"field": "name", "value_type": type(name).__name__},
            )
        return name

    @staticmethod
    def _validate_expiry(
        expires_at: datetime | None,
        *,
        now: datetime,
    ) -> datetime | None:
        if expires_at is None:
            return None
        normalized = ensure_utc(expires_at, field_name="expires_at")
        if normalized <= now:
            raise ValidationError(
                "API key expires_at must be in the future",
                details={"field": "expires_at"},
            )
        return normalized

    def set_principal(self, principal: Principal) -> Principal:
        """Store or replace a principal and return the immutable stored value."""

        if not isinstance(principal, Principal):
            raise TypeError("principal must be a Principal")
        with self._lock:
            self._principals[principal.principal_id] = principal
            return principal

    register_principal = set_principal
    save_principal = set_principal

    def get_principal(self, principal_id: str) -> Principal | None:
        """Return an immutable principal snapshot or ``None`` when absent."""

        with self._lock:
            return self._principals.get(principal_id)

    def disable_principal(
        self,
        principal_id: str,
        *,
        disabled_at: datetime | None = None,
    ) -> Principal:
        """Disable a principal so all of its API keys fail verification."""

        timestamp = (
            self._now()
            if disabled_at is None
            else ensure_utc(disabled_at, field_name="disabled_at")
        )
        with self._lock:
            current = self._principals.get(principal_id)
            if current is None:
                raise PrincipalNotFoundError(principal_id)
            disabled = replace(
                current,
                enabled=False,
                disabled_at=current.disabled_at or timestamp,
            )
            self._principals[principal_id] = disabled
            return disabled

    def create_api_key(
        self,
        principal: Principal | str,
        *,
        name: str,
        scopes: Iterable[str] | None = None,
        expires_at: datetime | None = None,
        key_id: str | None = None,
    ) -> CreatedApiKey:
        """Create an API key and return its plaintext exactly once."""

        if isinstance(principal, str):
            with self._lock:
                resolved_principal = self._principals.get(principal)
            if resolved_principal is None:
                raise PrincipalNotFoundError(principal)
        elif isinstance(principal, Principal):
            resolved_principal = principal
            with self._lock:
                stored_principal = self._principals.get(principal.principal_id)
                if stored_principal is None:
                    if not principal.enabled:
                        raise PrincipalDisabledError(principal.principal_id)
                    self._principals[principal.principal_id] = principal
                else:
                    resolved_principal = stored_principal
        else:
            raise TypeError("principal must be a Principal or principal id")
        if not resolved_principal.enabled:
            raise PrincipalDisabledError(resolved_principal.principal_id)

        validated_name = self._validate_key_name(name)
        key_scopes = (
            resolved_principal.scopes
            if scopes is None
            else normalize_scopes(scopes)
        )
        if not scopes_covered_by(resolved_principal.scopes, key_scopes):
            raise ScopeValidationError(
                "API key scopes must be covered by the principal's scopes",
                details={"principal_id": resolved_principal.principal_id},
            )
        created_at = self._now()
        validated_expiry = self._validate_expiry(expires_at, now=created_at)

        if key_id is not None:
            if (
                not isinstance(key_id, str)
                or API_KEY_ID_PATTERN.fullmatch(key_id) is None
            ):
                raise ValidationError(
                    "key_id contains invalid characters or length",
                    details={"field": "key_id"},
                )

        with self._lock:
            if key_id is None:
                generated_key_id = self._generate_key_id_locked()
            else:
                if key_id in self._records or key_id in self._reserved_key_ids:
                    raise ValidationError(
                        f"API key id {key_id!r} already exists",
                        details={"field": "key_id"},
                    )
                generated_key_id = key_id
            self._reserved_key_ids.add(generated_key_id)

        secret = secrets.token_urlsafe(DEFAULT_SECRET_BYTES)
        plaintext = f"{API_KEY_PREFIX}{generated_key_id}.{secret}"
        try:
            digest, salt = self._hasher.hash_secret(secret)
            metadata = ApiKeyMetadata(
                key_id=generated_key_id,
                principal_id=resolved_principal.principal_id,
                name=validated_name,
                scopes=key_scopes,
                enabled=True,
                created_at=created_at,
                expires_at=validated_expiry,
            )
            record = ApiKeyRecord(
                key_id=generated_key_id,
                principal_id=resolved_principal.principal_id,
                name=validated_name,
                scopes=key_scopes,
                created_at=created_at,
                secret_digest=digest,
                secret_salt=salt,
                digest_algorithm=DIGEST_PBKDF2_SHA256,
                digest_iterations=self._hasher.iterations,
                enabled=True,
                expires_at=validated_expiry,
            )
            with self._lock:
                self._records[generated_key_id] = record
                self._reserved_key_ids.discard(generated_key_id)
        except BaseException:
            with self._lock:
                self._reserved_key_ids.discard(generated_key_id)
            raise

        return CreatedApiKey(
            key_id=generated_key_id,
            metadata=metadata,
            api_key=plaintext,
        )

    def _generate_key_id_locked(self) -> str:
        while True:
            candidate = secrets.token_urlsafe(DEFAULT_KEY_ID_BYTES)
            if (
                API_KEY_ID_PATTERN.fullmatch(candidate) is not None
                and candidate not in self._records
                and candidate not in self._reserved_key_ids
            ):
                return candidate

    def get_api_key(self, key_id: str) -> ApiKeyMetadata | None:
        """Return safe API-key metadata or ``None`` when absent."""

        with self._lock:
            record = self._records.get(key_id)
            return record.to_metadata() if record is not None else None

    get_api_key_metadata = get_api_key

    def list_api_keys(self, principal_id: str | None = None) -> list[ApiKeyMetadata]:
        """List safe key metadata, optionally filtered by principal id."""

        with self._lock:
            records = sorted(self._records.values(), key=lambda record: record.key_id)
            if principal_id is not None:
                records = [
                    record
                    for record in records
                    if record.principal_id == principal_id
                ]
            return [record.to_metadata() for record in records]

    def revoke_api_key(
        self,
        key_id: str,
        *,
        revoked_at: datetime | None = None,
    ) -> ApiKeyMetadata:
        """Revoke a key idempotently and return its updated metadata."""

        timestamp = (
            self._now()
            if revoked_at is None
            else ensure_utc(revoked_at, field_name="revoked_at")
        )
        with self._lock:
            record = self._records.get(key_id)
            if record is None:
                raise ApiKeyNotFoundError(key_id)
            if record.revoked_at is None:
                record = replace(record, revoked_at=timestamp)
                self._records[key_id] = record
            return record.to_metadata()

    def verify_api_key(
        self,
        api_key: str,
        *,
        now: datetime | None = None,
    ) -> Principal:
        """Verify a key and return the owning principal, updating last use."""

        current_time = self._now() if now is None else ensure_utc(now, field_name="now")
        try:
            parsed = parse_api_key(api_key)
        except InvalidApiKeyError:
            self._hasher.dummy_verify()
            raise

        with self._lock:
            record = self._records.get(parsed.key_id)
        if record is None:
            self._hasher.dummy_verify()
            raise InvalidApiKeyError()

        if not self._hasher.verify_secret(parsed.secret, record):
            raise InvalidApiKeyError()

        with self._lock:
            latest_record = self._records.get(parsed.key_id)
            if latest_record is None:
                raise InvalidApiKeyError()
            if latest_record.revoked_at is not None:
                raise ApiKeyRevokedError(latest_record.key_id)
            if not latest_record.enabled:
                raise InvalidApiKeyError()
            principal = self._principals.get(latest_record.principal_id)
            if principal is None:
                raise PrincipalNotFoundError(latest_record.principal_id)
            if not principal.enabled:
                raise PrincipalDisabledError(principal.principal_id)
            if latest_record.is_expired(current_time):
                raise ApiKeyExpiredError(latest_record.key_id)
            self._records[parsed.key_id] = replace(
                latest_record,
                last_used_at=current_time,
            )
            return replace(
                principal,
                scopes=intersect_scopes(principal.scopes, latest_record.scopes),
            )

    authenticate = verify_api_key

    def __repr__(self) -> str:
        with self._lock:
            return (
                f"{type(self).__name__}(principals={len(self._principals)}, "
                f"api_keys={len(self._records)})"
            )


class InMemoryApiKeyService(InMemoryApiKeyStore):
    """Explicit service-named alias for :class:`InMemoryApiKeyStore`."""


ApiKeyService = InMemoryApiKeyService


__all__ = [
    "DEFAULT_DIGEST_BYTES",
    "DEFAULT_KEY_ID_BYTES",
    "DEFAULT_PBKDF2_ITERATIONS",
    "DEFAULT_SALT_BYTES",
    "DEFAULT_SECRET_BYTES",
    "MAX_API_KEY_LENGTH",
    "MIN_SECRET_LENGTH",
    "ApiKeyHasher",
    "ApiKeyService",
    "InMemoryApiKeyService",
    "InMemoryApiKeyStore",
    "ParsedApiKey",
    "parse_api_key",
]

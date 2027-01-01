"""TOTP (RFC 6238) and single-use backup recovery codes."""

from __future__ import annotations

import hmac
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from threading import RLock
from typing import Any

from ._validation import (
    datetime_from_iso,
    ensure_utc,
    require_key,
    require_mapping,
    utc_now,
    validate_identifier,
)
from .errors import (
    IdentityError,
    IdentityValidationError,
    InvalidBackupCodeError,
    InvalidMfaCodeError,
    MfaAlreadyEnabledError,
    MfaNotEnabledError,
    StateImportError,
)
from .models import is_sha256_hex

from ._totp import (
    BACKUP_CODE_ALPHABET,
    DEFAULT_BACKUP_CODE_COUNT,
    DEFAULT_BACKUP_CODE_LENGTH,
    DEFAULT_TOTP_ALGORITHM,
    DEFAULT_TOTP_DIGITS,
    DEFAULT_TOTP_DRIFT,
    DEFAULT_TOTP_PERIOD,
    DEFAULT_TOTP_SECRET_BYTES,
    SUPPORTED_TOTP_ALGORITHMS,
    _validate_totp_params,
    build_provisioning_uri,
    decode_totp_secret,
    generate_backup_codes,
    generate_totp_secret,
    hash_backup_code,
    hotp,
    normalize_backup_code,
    totp_code,
    totp_counter,
)

@dataclass(frozen=True)
class MfaEnrollment:
    """A user's TOTP enrollment and hashed backup codes."""

    user_id: str
    secret: str
    enabled: bool = False
    created_at: datetime = field(default_factory=utc_now)
    last_accepted_counter: int | None = None
    backup_code_hashes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "user_id",
            validate_identifier(self.user_id, field_name="user_id"),
        )
        decode_totp_secret(self.secret)
        if not isinstance(self.enabled, bool):
            raise IdentityValidationError(
                "enabled must be a boolean",
                details={"field": "enabled"},
            )
        object.__setattr__(
            self,
            "created_at",
            ensure_utc(self.created_at, field_name="created_at"),
        )
        if self.last_accepted_counter is not None:
            if (
                isinstance(self.last_accepted_counter, bool)
                or not isinstance(self.last_accepted_counter, int)
                or self.last_accepted_counter < 0
            ):
                raise IdentityValidationError(
                    "last_accepted_counter must be a non-negative integer or None",
                    details={"field": "last_accepted_counter"},
                )
        hashes = tuple(self.backup_code_hashes)
        if any(not is_sha256_hex(item) for item in hashes):
            raise IdentityValidationError(
                "backup_code_hashes must contain SHA-256 hex digests",
                details={"field": "backup_code_hashes"},
            )
        if len(set(hashes)) != len(hashes):
            raise IdentityValidationError(
                "backup_code_hashes must be unique",
                details={"field": "backup_code_hashes"},
            )
        object.__setattr__(self, "backup_code_hashes", hashes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "secret": self.secret,
            "enabled": self.enabled,
            "created_at": self.created_at.isoformat(),
            "last_accepted_counter": self.last_accepted_counter,
            "backup_code_hashes": list(self.backup_code_hashes),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MfaEnrollment:
        mapping = require_mapping(data, field_name="mfa_enrollment")
        hashes = mapping.get("backup_code_hashes", [])
        if not isinstance(hashes, (list, tuple)):
            raise IdentityValidationError(
                "backup_code_hashes must be a list",
                details={"field": "backup_code_hashes"},
            )
        return cls(
            user_id=require_key(mapping, "user_id", field_name="mfa_enrollment"),
            secret=require_key(mapping, "secret", field_name="mfa_enrollment"),
            enabled=mapping.get("enabled", False),
            created_at=datetime_from_iso(
                require_key(mapping, "created_at", field_name="mfa_enrollment"),
                field_name="created_at",
                required=True,
            ),
            last_accepted_counter=mapping.get("last_accepted_counter"),
            backup_code_hashes=tuple(hashes),
        )


@dataclass(frozen=True)
class MfaSetup:
    """Enrollment result containing one-time setup material."""

    enrollment: MfaEnrollment
    provisioning_uri: str
    backup_codes: tuple[str, ...] = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "backup_codes", tuple(self.backup_codes))


class MfaManager:
    """In-memory TOTP manager with replay protection and backup codes."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] | None = None,
        issuer: str = "FlowForge",
        period: int = DEFAULT_TOTP_PERIOD,
        digits: int = DEFAULT_TOTP_DIGITS,
        algorithm: str = DEFAULT_TOTP_ALGORITHM,
        drift_windows: int = DEFAULT_TOTP_DRIFT,
        backup_code_count: int = DEFAULT_BACKUP_CODE_COUNT,
        backup_code_length: int = DEFAULT_BACKUP_CODE_LENGTH,
        secret_factory: Callable[[], str] | None = None,
        backup_codes_factory: Callable[[int, int], Sequence[str]] | None = None,
    ) -> None:
        if clock is not None and not callable(clock):
            raise IdentityValidationError("clock must be callable", details={"field": "clock"})
        if not isinstance(issuer, str) or not issuer.strip():
            raise IdentityValidationError(
                "issuer must be a non-empty string",
                details={"field": "issuer"},
            )
        period, digits, algorithm, drift_windows = _validate_totp_params(
            period=period,
            digits=digits,
            algorithm=algorithm,
            drift_windows=drift_windows,
        )
        if (
            isinstance(backup_code_count, bool)
            or not isinstance(backup_code_count, int)
            or not 1 <= backup_code_count <= 100
        ):
            raise IdentityValidationError(
                "backup_code_count must be between 1 and 100",
                details={"field": "backup_code_count"},
            )
        if (
            isinstance(backup_code_length, bool)
            or not isinstance(backup_code_length, int)
            or not 4 <= backup_code_length <= 64
        ):
            raise IdentityValidationError(
                "backup_code_length must be between 4 and 64",
                details={"field": "backup_code_length"},
            )
        if secret_factory is not None and not callable(secret_factory):
            raise IdentityValidationError(
                "secret_factory must be callable",
                details={"field": "secret_factory"},
            )
        if backup_codes_factory is not None and not callable(backup_codes_factory):
            raise IdentityValidationError(
                "backup_codes_factory must be callable",
                details={"field": "backup_codes_factory"},
            )
        self._clock = clock
        self.issuer = issuer.strip()
        self.period = period
        self.digits = digits
        self.algorithm = algorithm
        self.drift_windows = drift_windows
        self.backup_code_count = backup_code_count
        self.backup_code_length = backup_code_length
        self._secret_factory = secret_factory
        self._backup_codes_factory = backup_codes_factory
        self._enrollments: dict[str, MfaEnrollment] = {}
        self._lock = RLock()

    def _now(self) -> datetime:
        raw = self._clock() if self._clock is not None else utc_now()
        return ensure_utc(raw, field_name="clock")

    def _make_backup_codes(self) -> tuple[list[str], tuple[str, ...]]:
        if self._backup_codes_factory is not None:
            codes = list(
                self._backup_codes_factory(
                    self.backup_code_count,
                    self.backup_code_length,
                )
            )
            if not codes:
                raise IdentityValidationError(
                    "backup_codes_factory must return at least one code",
                    details={"field": "backup_codes_factory"},
                )
        else:
            codes = generate_backup_codes(
                self.backup_code_count,
                self.backup_code_length,
            )
        hashes = tuple(hash_backup_code(code) for code in codes)
        if len(set(hashes)) != len(hashes):
            raise IdentityValidationError(
                "backup codes must be unique",
                details={"field": "backup_codes"},
            )
        return codes, hashes

    def enroll(self, user_id: str, *, account_name: str | None = None) -> MfaSetup:
        """Start enrollment and return the secret, URI, and backup codes once."""

        validated_user = validate_identifier(user_id, field_name="user_id")
        with self._lock:
            existing = self._enrollments.get(validated_user)
            if existing is not None and existing.enabled:
                raise MfaAlreadyEnabledError(validated_user)
            secret = (
                self._secret_factory()
                if self._secret_factory is not None
                else generate_totp_secret()
            )
            decode_totp_secret(secret)
            codes, hashes = self._make_backup_codes()
            enrollment = MfaEnrollment(
                user_id=validated_user,
                secret=secret,
                enabled=False,
                created_at=self._now(),
                last_accepted_counter=None,
                backup_code_hashes=hashes,
            )
            self._enrollments[validated_user] = enrollment
            uri = build_provisioning_uri(
                secret,
                account_name or validated_user,
                issuer=self.issuer,
                digits=self.digits,
                period=self.period,
                algorithm=self.algorithm,
            )
            return MfaSetup(enrollment, uri, tuple(codes))

    def _verify_counter(self, enrollment: MfaEnrollment, code: object) -> int:
        if not isinstance(code, str):
            raise InvalidMfaCodeError(enrollment.user_id, reason="malformed")
        candidate = code.strip()
        if len(candidate) != self.digits or not candidate.isdigit():
            raise InvalidMfaCodeError(enrollment.user_id, reason="malformed")
        current = totp_counter(self._now(), self.period)
        matches: list[int] = []
        for offset in range(-self.drift_windows, self.drift_windows + 1):
            counter = current + offset
            if counter < 0:
                continue
            expected = hotp(
                enrollment.secret,
                counter,
                digits=self.digits,
                algorithm=self.algorithm,
            )
            if hmac.compare_digest(expected, candidate):
                matches.append(counter)
        if not matches:
            raise InvalidMfaCodeError(enrollment.user_id, reason="invalid_code")
        last_accepted = enrollment.last_accepted_counter
        if last_accepted is not None:
            fresh = [counter for counter in matches if counter > last_accepted]
            if not fresh:
                raise InvalidMfaCodeError(enrollment.user_id, reason="replayed")
            return min(fresh)
        return min(matches)

    def confirm_enrollment(self, user_id: str, code: str) -> MfaEnrollment:
        """Verify the first code and enable MFA."""

        validated_user = validate_identifier(user_id, field_name="user_id")
        with self._lock:
            enrollment = self._enrollments.get(validated_user)
            if enrollment is None:
                raise MfaNotEnabledError(validated_user)
            if enrollment.enabled:
                raise MfaAlreadyEnabledError(validated_user)
            counter = self._verify_counter(enrollment, code)
            updated = replace(
                enrollment,
                enabled=True,
                last_accepted_counter=counter,
            )
            self._enrollments[validated_user] = updated
            return updated

    def verify_code(self, user_id: str, code: str) -> int:
        """Verify a TOTP code and return the accepted time counter."""

        validated_user = validate_identifier(user_id, field_name="user_id")
        with self._lock:
            enrollment = self._enrollments.get(validated_user)
            if enrollment is None or not enrollment.enabled:
                raise MfaNotEnabledError(validated_user)
            counter = self._verify_counter(enrollment, code)
            updated = replace(enrollment, last_accepted_counter=counter)
            self._enrollments[validated_user] = updated
            return counter

    def verify(self, user_id: str, code: str) -> bool:
        """Boolean convenience wrapper around :meth:`verify_code`."""

        try:
            self.verify_code(user_id, code)
        except IdentityError:
            return False
        return True

    def verify_backup_code(self, user_id: str, code: str) -> bool:
        """Consume a single-use backup code or raise an explicit error."""

        validated_user = validate_identifier(user_id, field_name="user_id")
        with self._lock:
            enrollment = self._enrollments.get(validated_user)
            if enrollment is None or not enrollment.enabled:
                raise MfaNotEnabledError(validated_user)
            try:
                candidate_hash = hash_backup_code(code)
            except IdentityValidationError as exc:
                raise InvalidBackupCodeError(
                    validated_user,
                    reason="malformed",
                ) from exc
            matched_index: int | None = None
            for index, stored_hash in enumerate(enrollment.backup_code_hashes):
                if hmac.compare_digest(stored_hash, candidate_hash):
                    matched_index = index
            if matched_index is None:
                raise InvalidBackupCodeError(
                    validated_user,
                    reason="invalid_or_used",
                )
            remaining = tuple(
                stored_hash
                for index, stored_hash in enumerate(enrollment.backup_code_hashes)
                if index != matched_index
            )
            updated = replace(enrollment, backup_code_hashes=remaining)
            self._enrollments[validated_user] = updated
            return True

    def regenerate_backup_codes(self, user_id: str) -> tuple[str, ...]:
        """Replace backup codes for an enabled enrollment."""

        validated_user = validate_identifier(user_id, field_name="user_id")
        with self._lock:
            enrollment = self._enrollments.get(validated_user)
            if enrollment is None or not enrollment.enabled:
                raise MfaNotEnabledError(validated_user)
            codes, hashes = self._make_backup_codes()
            self._enrollments[validated_user] = replace(
                enrollment,
                backup_code_hashes=hashes,
            )
            return tuple(codes)

    def disable(self, user_id: str) -> MfaEnrollment:
        """Disable MFA and clear backup codes and replay state."""

        validated_user = validate_identifier(user_id, field_name="user_id")
        with self._lock:
            enrollment = self._enrollments.get(validated_user)
            if enrollment is None:
                raise MfaNotEnabledError(validated_user)
            updated = replace(
                enrollment,
                enabled=False,
                last_accepted_counter=None,
                backup_code_hashes=(),
            )
            self._enrollments[validated_user] = updated
            return updated

    def get_enrollment(self, user_id: str) -> MfaEnrollment | None:
        with self._lock:
            return self._enrollments.get(user_id)

    def list_enrollments(self) -> list[MfaEnrollment]:
        with self._lock:
            return sorted(
                self._enrollments.values(),
                key=lambda enrollment: enrollment.user_id,
            )

    def has_enabled(self, user_id: str) -> bool:
        with self._lock:
            enrollment = self._enrollments.get(user_id)
            return enrollment is not None and enrollment.enabled

    def provisioning_uri(
        self,
        user_id: str,
        *,
        account_name: str | None = None,
    ) -> str:
        with self._lock:
            enrollment = self._enrollments.get(user_id)
            if enrollment is None:
                raise MfaNotEnabledError(user_id)
            return build_provisioning_uri(
                enrollment.secret,
                account_name or user_id,
                issuer=self.issuer,
                digits=self.digits,
                period=self.period,
                algorithm=self.algorithm,
            )

    def export_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enrollments": [
                    enrollment.to_dict()
                    for enrollment in sorted(
                        self._enrollments.values(), key=lambda item: item.user_id
                    )
                ]
            }

    def replace_all(self, enrollments: Sequence[MfaEnrollment]) -> None:
        replacement: dict[str, MfaEnrollment] = {}
        for enrollment in enrollments:
            if not isinstance(enrollment, MfaEnrollment):
                raise StateImportError(
                    "enrollments must contain MfaEnrollment records",
                    reason="invalid_mfa_enrollment",
                    field="mfa",
                )
            if enrollment.user_id in replacement:
                raise StateImportError(
                    "Duplicate MFA enrollment in import",
                    reason="duplicate_mfa_enrollment",
                    field="mfa",
                )
            replacement[enrollment.user_id] = enrollment
        with self._lock:
            self._enrollments = replacement

    def import_state(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping) or not isinstance(
            state.get("enrollments"), list
        ):
            raise StateImportError(
                "MFA state must contain an enrollments list",
                reason="invalid_state",
                field="mfa",
            )
        try:
            enrollments = [
                MfaEnrollment.from_dict(item) for item in state["enrollments"]
            ]
        except (IdentityError, ValueError, TypeError, KeyError) as exc:
            raise StateImportError(
                "MFA state failed validation",
                reason="invalid_mfa_enrollment",
                field="mfa",
            ) from exc
        self.replace_all(enrollments)


__all__ = [
    "BACKUP_CODE_ALPHABET",
    "DEFAULT_BACKUP_CODE_COUNT",
    "DEFAULT_BACKUP_CODE_LENGTH",
    "DEFAULT_TOTP_ALGORITHM",
    "DEFAULT_TOTP_DIGITS",
    "DEFAULT_TOTP_DRIFT",
    "DEFAULT_TOTP_PERIOD",
    "DEFAULT_TOTP_SECRET_BYTES",
    "SUPPORTED_TOTP_ALGORITHMS",
    "MfaEnrollment",
    "MfaManager",
    "MfaSetup",
    "build_provisioning_uri",
    "decode_totp_secret",
    "generate_backup_codes",
    "generate_totp_secret",
    "hash_backup_code",
    "hotp",
    "normalize_backup_code",
    "totp_code",
    "totp_counter",
]

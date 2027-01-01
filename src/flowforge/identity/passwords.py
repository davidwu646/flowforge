"""PBKDF2 password hashing, history checks, and strength scoring."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import math
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .errors import IdentityValidationError, WeakPasswordError

HASH_ALGORITHM = "pbkdf2_sha256"
DEFAULT_ITERATIONS = 600_000
DEFAULT_SALT_BYTES = 16
DEFAULT_DIGEST_BYTES = 32
MIN_DIGEST_BYTES = 16
MAX_SUPPORTED_ITERATIONS = 10_000_000

COMMON_PASSWORDS: frozenset[str] = frozenset(
    {
        "password",
        "password1",
        "password123",
        "passw0rd",
        "p@ssw0rd",
        "123456",
        "1234567",
        "12345678",
        "123456789",
        "1234567890",
        "111111",
        "000000",
        "qwerty",
        "qwerty123",
        "abc123",
        "letmein",
        "welcome",
        "welcome1",
        "admin",
        "admin123",
        "login",
        "monkey",
        "dragon",
        "football",
        "iloveyou",
        "sunshine",
        "master",
        "shadow",
        "superman",
        "trustno1",
    }
)

_SEQUENCE_STEP = 1
_STRENGTH_LABELS = ("very_weak", "weak", "fair", "strong", "very_strong")


@dataclass(frozen=True)
class ParsedPasswordHash:
    """Decoded components of an encoded password hash."""

    algorithm: str
    iterations: int
    salt: bytes
    digest: bytes


@dataclass(frozen=True)
class StrengthResult:
    """Heuristic password strength score and feedback codes."""

    score: int
    entropy_bits: float
    feedback: tuple[str, ...]

    @property
    def label(self) -> str:
        return _STRENGTH_LABELS[self.score]


@dataclass(frozen=True)
class PasswordViolation:
    """A single password policy violation with a stable machine code."""

    code: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True)
class PasswordPolicy:
    """Configurable password policy with code-based violation reporting."""

    min_length: int = 12
    max_length: int = 128
    require_uppercase: bool = True
    require_lowercase: bool = True
    require_digit: bool = True
    require_symbol: bool = True
    history_size: int = 5

    def __post_init__(self) -> None:
        for field_name in ("min_length", "max_length", "history_size"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise IdentityValidationError(
                    f"{field_name} must be an integer",
                    details={"field": field_name},
                )
        if self.min_length < 1:
            raise IdentityValidationError(
                "min_length must be at least 1",
                details={"field": "min_length"},
            )
        if self.max_length < self.min_length:
            raise IdentityValidationError(
                "max_length must be greater than or equal to min_length",
                details={"field": "max_length"},
            )
        if self.history_size < 0:
            raise IdentityValidationError(
                "history_size must be non-negative",
                details={"field": "history_size"},
            )
        for field_name in (
            "require_uppercase",
            "require_lowercase",
            "require_digit",
            "require_symbol",
        ):
            if not isinstance(getattr(self, field_name), bool):
                raise IdentityValidationError(
                    f"{field_name} must be a boolean",
                    details={"field": field_name},
                )

    def validate(self, password: object) -> list[PasswordViolation]:
        """Return all policy violations for *password*."""

        if not isinstance(password, str):
            return [
                PasswordViolation(
                    "invalid_type",
                    "Password must be a string",
                )
            ]
        violations: list[PasswordViolation] = []
        if len(password) < self.min_length:
            violations.append(
                PasswordViolation(
                    "too_short",
                    f"Password must be at least {self.min_length} characters",
                )
            )
        if len(password) > self.max_length:
            violations.append(
                PasswordViolation(
                    "too_long",
                    f"Password must be at most {self.max_length} characters",
                )
            )
        if self.require_uppercase and not any(char.isupper() for char in password):
            violations.append(
                PasswordViolation(
                    "missing_uppercase",
                    "Password must contain an uppercase letter",
                )
            )
        if self.require_lowercase and not any(char.islower() for char in password):
            violations.append(
                PasswordViolation(
                    "missing_lowercase",
                    "Password must contain a lowercase letter",
                )
            )
        if self.require_digit and not any(char.isdigit() for char in password):
            violations.append(
                PasswordViolation(
                    "missing_digit",
                    "Password must contain a digit",
                )
            )
        if self.require_symbol and not any(
            not char.isalnum() and not char.isspace() for char in password
        ):
            violations.append(
                PasswordViolation(
                    "missing_symbol",
                    "Password must contain a symbol",
                )
            )
        return violations

    def validate_or_raise(self, password: object) -> None:
        """Raise :class:`WeakPasswordError` when *password* fails policy."""

        violations = self.validate(password)
        if violations:
            raise WeakPasswordError(violations)


class PasswordHasher:
    """PBKDF2-HMAC-SHA256 password hasher with an encoded hash format.

    Encoded values have the form ``pbkdf2_sha256$iterations$salt_b64$digest_b64``.
    """

    def __init__(
        self,
        iterations: int = DEFAULT_ITERATIONS,
        *,
        salt_bytes: int = DEFAULT_SALT_BYTES,
        digest_bytes: int = DEFAULT_DIGEST_BYTES,
        algorithm: str = HASH_ALGORITHM,
        salt_factory: Callable[[], bytes] | None = None,
    ) -> None:
        if algorithm != HASH_ALGORITHM:
            raise IdentityValidationError(
                f"algorithm must be {HASH_ALGORITHM!r}",
                details={"field": "algorithm"},
            )
        if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 1:
            raise IdentityValidationError(
                "iterations must be a positive integer",
                details={"field": "iterations"},
            )
        if (
            isinstance(salt_bytes, bool)
            or not isinstance(salt_bytes, int)
            or salt_bytes < 1
        ):
            raise IdentityValidationError(
                "salt_bytes must be a positive integer",
                details={"field": "salt_bytes"},
            )
        if (
            isinstance(digest_bytes, bool)
            or not isinstance(digest_bytes, int)
            or digest_bytes < MIN_DIGEST_BYTES
        ):
            raise IdentityValidationError(
                f"digest_bytes must be at least {MIN_DIGEST_BYTES}",
                details={"field": "digest_bytes"},
            )
        if salt_factory is not None and not callable(salt_factory):
            raise IdentityValidationError(
                "salt_factory must be callable",
                details={"field": "salt_factory"},
            )
        self.algorithm = algorithm
        self.iterations = iterations
        self.salt_bytes = salt_bytes
        self.digest_bytes = digest_bytes
        self._salt_factory = salt_factory
        self._dummy_hash: str | None = None

    def _make_salt(self) -> bytes:
        if self._salt_factory is not None:
            salt = self._salt_factory()
        else:
            salt = secrets.token_bytes(self.salt_bytes)
        if not isinstance(salt, (bytes, bytearray)) or not salt:
            raise IdentityValidationError(
                "salt_factory must return non-empty bytes",
                details={"field": "salt"},
            )
        return bytes(salt)

    def hash(self, password: str, *, salt: bytes | None = None) -> str:
        """Hash *password* with a per-password salt and encode the result."""

        if not isinstance(password, str):
            raise IdentityValidationError(
                "password must be a string",
                details={"field": "password"},
            )
        if salt is None:
            salt_bytes = self._make_salt()
        else:
            if not isinstance(salt, (bytes, bytearray)) or not salt:
                raise IdentityValidationError(
                    "salt must be non-empty bytes",
                    details={"field": "salt"},
                )
            salt_bytes = bytes(salt)
        try:
            password_bytes = password.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise IdentityValidationError(
                "password must be valid UTF-8",
                details={"field": "password"},
            ) from exc
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password_bytes,
            salt_bytes,
            self.iterations,
            dklen=self.digest_bytes,
        )
        salt_b64 = base64.b64encode(salt_bytes).decode("ascii")
        digest_b64 = base64.b64encode(digest).decode("ascii")
        return f"{self.algorithm}${self.iterations}${salt_b64}${digest_b64}"

    def parse(self, encoded: str) -> ParsedPasswordHash:
        """Decode an encoded hash or raise :class:`IdentityValidationError`."""

        if not isinstance(encoded, str):
            raise IdentityValidationError(
                "encoded password hash must be a string",
                details={"field": "encoded"},
            )
        parts = encoded.split("$")
        if len(parts) != 4:
            raise IdentityValidationError(
                "Invalid encoded password hash",
                details={"reason": "invalid_format"},
            )
        algorithm, iterations_text, salt_text, digest_text = parts
        if algorithm != self.algorithm:
            raise IdentityValidationError(
                "Unsupported password hash algorithm",
                details={"reason": "unsupported_algorithm"},
            )
        try:
            iterations = int(iterations_text)
        except ValueError as exc:
            raise IdentityValidationError(
                "Invalid password hash iterations",
                details={"reason": "invalid_iterations"},
            ) from exc
        if iterations < 1 or iterations > MAX_SUPPORTED_ITERATIONS:
            raise IdentityValidationError(
                "Password hash iterations out of range",
                details={"reason": "invalid_iterations"},
            )
        try:
            salt = base64.b64decode(salt_text.encode("ascii"), validate=True)
            digest = base64.b64decode(digest_text.encode("ascii"), validate=True)
        except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
            raise IdentityValidationError(
                "Invalid password hash encoding",
                details={"reason": "invalid_base64"},
            ) from exc
        if not salt or len(digest) < MIN_DIGEST_BYTES:
            raise IdentityValidationError(
                "Invalid password hash components",
                details={"reason": "invalid_components"},
            )
        return ParsedPasswordHash(algorithm, iterations, salt, digest)

    def verify(self, password: str, encoded: str) -> bool:
        """Verify *password* against *encoded* in constant time."""

        if not isinstance(password, str) or not isinstance(encoded, str):
            return False
        try:
            parsed = self.parse(encoded)
            password_bytes = password.encode("utf-8")
        except (IdentityValidationError, UnicodeEncodeError):
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256",
            password_bytes,
            parsed.salt,
            parsed.iterations,
            dklen=len(parsed.digest),
        )
        return hmac.compare_digest(actual, parsed.digest)

    def needs_rehash(
        self,
        encoded: str,
        *,
        target_iterations: int | None = None,
    ) -> bool:
        """Return whether *encoded* should be upgraded to current settings."""

        target = self.iterations if target_iterations is None else target_iterations
        if isinstance(target, bool) or not isinstance(target, int) or target < 1:
            raise IdentityValidationError(
                "target_iterations must be a positive integer",
                details={"field": "target_iterations"},
            )
        try:
            parsed = self.parse(encoded)
        except IdentityValidationError:
            return True
        return (
            parsed.algorithm != self.algorithm
            or parsed.iterations < target
            or len(parsed.digest) != self.digest_bytes
            or len(parsed.salt) < self.salt_bytes
        )

    def _dummy_digest(self) -> str:
        if self._dummy_hash is None:
            self._dummy_hash = self.hash("flowforge-dummy-password-for-timing")
        return self._dummy_hash

    def verify_dummy(self, password: str) -> None:
        """Run a full verification against a dummy hash for timing parity."""

        self.verify(password, self._dummy_digest())


def is_password_reused(
    password: str,
    history: Sequence[str],
    hasher: PasswordHasher,
    *,
    history_size: int | None = None,
) -> bool:
    """Return whether *password* matches any encoded hash in *history*."""

    entries = history if history_size is None else history[:history_size]
    matched = False
    for encoded in entries:
        if hasher.verify(password, encoded):
            matched = True
    return matched


def update_password_history(
    history: Sequence[str],
    new_hash: str,
    *,
    size: int,
) -> tuple[str, ...]:
    """Prepend *new_hash* and keep at most *size* history entries."""

    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise IdentityValidationError(
            "size must be a non-negative integer",
            details={"field": "size"},
        )
    if size == 0:
        return ()
    return (new_hash, *history)[:size]


def estimate_entropy(password: str) -> float:
    """Estimate raw character-pool entropy in bits."""

    if not isinstance(password, str) or not password:
        return 0.0
    pool = 0
    if any(char.islower() for char in password):
        pool += 26
    if any(char.isupper() for char in password):
        pool += 26
    if any(char.isdigit() for char in password):
        pool += 10
    if any(char == " " for char in password):
        pool += 1
    if any(not char.isalnum() and not char.isspace() for char in password):
        pool += 33
    if any(not char.isascii() for char in password):
        pool += 100
    if pool == 0:
        return 0.0
    return len(password) * math.log2(pool)


def _run_penalties(password: str) -> tuple[float, list[str]]:
    feedback: list[str] = []
    penalty = 0.0
    repeated_penalty = 0.0
    run_length = 1
    for index in range(1, len(password)):
        if password[index] == password[index - 1]:
            run_length += 1
        else:
            if run_length >= 3:
                repeated_penalty += 6.0 * (run_length - 1)
            run_length = 1
    if run_length >= 3:
        repeated_penalty += 6.0 * (run_length - 1)
    if repeated_penalty:
        penalty += repeated_penalty
        feedback.append("repeated_characters")

    sequential_penalty = 0.0
    run_length = 1
    direction = 0
    for index in range(1, len(password)):
        left, right = password[index - 1], password[index]
        step = ord(right) - ord(left)
        if (
            left.isascii()
            and right.isascii()
            and left.isalnum()
            and right.isalnum()
            and abs(step) == _SEQUENCE_STEP
        ):
            current_direction = 1 if step > 0 else -1
            if direction in (0, current_direction):
                direction = current_direction
                run_length += 1
            else:
                if run_length >= 3:
                    sequential_penalty += 6.0 * run_length
                direction = current_direction
                run_length = 2
        else:
            if run_length >= 3:
                sequential_penalty += 6.0 * run_length
            run_length = 1
            direction = 0
    if run_length >= 3:
        sequential_penalty += 6.0 * run_length
    if sequential_penalty:
        penalty += sequential_penalty
        feedback.append("sequential_characters")

    for period in range(1, len(password) // 2 + 1):
        if len(password) % period == 0:
            block = password[:period]
            if block * (len(password) // period) == password:
                repetitions = len(password) // period
                penalty += 12.0 * (repetitions - 1)
                feedback.append("repeated_pattern")
                break
    return penalty, feedback


def score_password(password: object) -> StrengthResult:
    """Score a password from 0 (very weak) to 4 (very strong)."""

    if not isinstance(password, str):
        return StrengthResult(0, 0.0, ("invalid_type",))
    if not password:
        return StrengthResult(0, 0.0, ("empty", "too_short"))
    if password.casefold() in COMMON_PASSWORDS:
        return StrengthResult(0, 0.0, ("common_password",))

    raw_entropy = estimate_entropy(password)
    penalty, feedback = _run_penalties(password)
    adjusted = max(0.0, raw_entropy - penalty)
    if adjusted >= 80.0:
        score = 4
    elif adjusted >= 60.0:
        score = 3
    elif adjusted >= 40.0:
        score = 2
    elif adjusted >= 25.0:
        score = 1
    else:
        score = 0

    if score < 4:
        if not any(char.islower() for char in password):
            feedback.append("add_lowercase")
        if not any(char.isupper() for char in password):
            feedback.append("add_uppercase")
        if not any(char.isdigit() for char in password):
            feedback.append("add_digit")
        if not any(not char.isalnum() and not char.isspace() for char in password):
            feedback.append("add_symbol")
        if len(password) < 12:
            feedback.append("add_length")
        if score <= 1 and len(password) < 16:
            feedback.append("increase_length")
    deduped = tuple(dict.fromkeys(feedback))
    return StrengthResult(score, round(adjusted, 3), deduped)


__all__ = [
    "COMMON_PASSWORDS",
    "DEFAULT_DIGEST_BYTES",
    "DEFAULT_ITERATIONS",
    "DEFAULT_SALT_BYTES",
    "HASH_ALGORITHM",
    "MAX_SUPPORTED_ITERATIONS",
    "MIN_DIGEST_BYTES",
    "ParsedPasswordHash",
    "PasswordPolicy",
    "PasswordViolation",
    "PasswordHasher",
    "StrengthResult",
    "estimate_entropy",
    "is_password_reused",
    "score_password",
    "update_password_history",
]

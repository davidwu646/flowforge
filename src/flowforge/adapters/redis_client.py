"""Redis client protocol, configuration, and namespaced key construction."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote, unquote, urlsplit

from .errors import RedisValidationError

DEFAULT_REDIS_ENV_PREFIX = "FLOWFORGE_REDIS_"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"
DEFAULT_REDIS_PORT = 6379
DEFAULT_REDIS_DB = 0
DEFAULT_SOCKET_TIMEOUT = 5.0
VALID_REDIS_SCHEMES = frozenset({"redis", "rediss"})

_SEGMENT_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")


@runtime_checkable
class RedisClient(Protocol):
    """Minimal duck-typed Redis command surface used by the adapters.

    Implementations typically wrap ``redis.Redis`` or a compatible client.
    The core package never imports the third-party ``redis`` package.
    """

    def get(self, name: str) -> Any: ...

    def set(
        self,
        name: str,
        value: str,
        *,
        nx: bool = False,
        xx: bool = False,
        ex: int | None = None,
        px: int | None = None,
    ) -> Any: ...

    def delete(self, *names: str) -> Any: ...

    def incr(self, name: str, amount: int = 1) -> Any: ...

    def expire(self, name: str, time: int) -> Any: ...

    def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any: ...

    def publish(self, channel: str, message: str) -> Any: ...

    def subscribe(self, *channels: str) -> Any: ...

    def psubscribe(self, *patterns: str) -> Any: ...

    def sadd(self, name: str, *values: Any) -> Any: ...

    def smembers(self, name: str) -> Any: ...

    def srem(self, name: str, *values: Any) -> Any: ...


def _validate_text(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RedisValidationError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name, "value": repr(value)},
        )
    return value.strip()


def _validate_positive_float(value: object, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RedisValidationError(
            f"{field_name} must be a positive number",
            details={"field": field_name, "value": repr(value)},
        )
    result = float(value)
    if not isfinite(result) or result <= 0:
        raise RedisValidationError(
            f"{field_name} must be a positive finite number",
            details={"field": field_name, "value": repr(value)},
        )
    return result


def _validate_port(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise RedisValidationError(
            "RedisConfig.port must be between 1 and 65535",
            details={"field": "port", "value": repr(value)},
        )
    return value


def _validate_db(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RedisValidationError(
            "RedisConfig.db must be a non-negative integer",
            details={"field": "db", "value": repr(value)},
        )
    return value


def _parse_url(url: str) -> tuple[str, str | None, str, int, int, str]:
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise RedisValidationError("invalid Redis URL", details={"field": "url"}) from exc
    scheme = parsed.scheme.lower()
    if scheme not in VALID_REDIS_SCHEMES:
        raise RedisValidationError(
            "Redis URL scheme must be redis:// or rediss://",
            details={"scheme": parsed.scheme},
        )
    if not parsed.hostname:
        raise RedisValidationError("Redis URL must include a host", details={"field": "url"})
    try:
        port = parsed.port if parsed.port is not None else DEFAULT_REDIS_PORT
    except ValueError as exc:
        raise RedisValidationError(
            "Redis URL has an invalid port", details={"field": "url"}
        ) from exc
    port = _validate_port(port)
    path = parsed.path
    if path in ("", "/"):
        db = DEFAULT_REDIS_DB
    elif path.startswith("/") and path[1:].isdigit():
        db = _validate_db(int(path[1:]))
    else:
        raise RedisValidationError(
            "Redis URL path must be empty or a database number",
            details={"path": path},
        )
    if parsed.query or parsed.fragment:
        raise RedisValidationError(
            "Redis URL query and fragment components are not supported",
            details={"field": "url"},
        )
    username = unquote(parsed.username) if parsed.username is not None else None
    password = unquote(parsed.password) if parsed.password is not None else ""
    return scheme, username, parsed.hostname, port, db, password


@dataclass(frozen=True, slots=True, init=False)
class RedisConfig:
    """Immutable Redis settings with URL parsing and credential redaction."""

    scheme: str
    host: str
    port: int
    db: int
    password: str
    username: str | None
    socket_timeout: float

    def __init__(
        self,
        url: str | None = None,
        *,
        scheme: str | None = None,
        host: str = "localhost",
        port: int = DEFAULT_REDIS_PORT,
        db: int = DEFAULT_REDIS_DB,
        password: str = "",
        username: str | None = None,
        socket_timeout: float = DEFAULT_SOCKET_TIMEOUT,
    ) -> None:
        if url is not None:
            normalized_url = _validate_text(url, field_name="url")
            parsed_scheme, parsed_user, parsed_host, parsed_port, parsed_db, parsed_password = (
                _parse_url(normalized_url)
            )
            if username is None:
                username = parsed_user
            if port == DEFAULT_REDIS_PORT:
                port = parsed_port
            if db == DEFAULT_REDIS_DB:
                db = parsed_db
            if not password:
                password = parsed_password
            host = parsed_host
            if scheme is None:
                scheme = parsed_scheme
            elif scheme.lower() != parsed_scheme:
                raise RedisValidationError(
                    "RedisConfig.scheme conflicts with the URL scheme",
                    details={"field": "scheme", "scheme": scheme},
                )
        else:
            scheme = "redis" if scheme is None else scheme.lower()
            host = _validate_text(host, field_name="host")
            port = _validate_port(port)
            db = _validate_db(db)
        if scheme not in VALID_REDIS_SCHEMES:
            raise RedisValidationError(
                "RedisConfig.scheme must be redis or rediss",
                details={"field": "scheme", "value": repr(scheme)},
            )
        if username is not None and not isinstance(username, str):
            raise RedisValidationError(
                "RedisConfig.username must be a string or None",
                details={"field": "username"},
            )
        if not isinstance(password, str):
            raise RedisValidationError(
                "RedisConfig.password must be a string",
                details={"field": "password", "value_type": type(password).__name__},
            )
        object.__setattr__(self, "scheme", scheme)
        object.__setattr__(self, "host", host)
        object.__setattr__(self, "port", port)
        object.__setattr__(self, "db", db)
        object.__setattr__(self, "password", password)
        object.__setattr__(self, "username", username or None)
        object.__setattr__(
            self,
            "socket_timeout",
            _validate_positive_float(socket_timeout, field_name="socket_timeout"),
        )

    @classmethod
    def from_url(cls, url: str, *, socket_timeout: float = DEFAULT_SOCKET_TIMEOUT) -> RedisConfig:
        """Parse a ``redis://`` or ``rediss://`` URL."""

        return cls(url=url, socket_timeout=socket_timeout)

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        prefix: str = DEFAULT_REDIS_ENV_PREFIX,
    ) -> RedisConfig:
        """Load configuration from ``FLOWFORGE_REDIS_*`` variables."""

        source = os.environ if env is None else env
        if not isinstance(source, Mapping):
            raise RedisValidationError("env must be a mapping")
        if not isinstance(prefix, str) or not prefix:
            raise RedisValidationError("prefix must be a non-empty string")

        def get(name: str) -> str | None:
            for key in (
                prefix + name,
                prefix + name.upper(),
                prefix.upper() + name.upper(),
                prefix.lower() + name.upper(),
            ):
                value = source.get(key)
                if value not in (None, ""):
                    return value
            return None

        raw_url = get("url")
        defaults = cls()
        base = cls.from_url(raw_url) if raw_url is not None else defaults
        host = get("host")
        port_raw = get("port")
        db_raw = get("db")
        password = get("password")
        username = get("username")
        timeout_raw = get("socket_timeout")
        return cls(
            scheme=base.scheme,
            host=base.host if host is None else host,
            port=base.port if port_raw is None else _env_int(port_raw, name="port"),
            db=base.db if db_raw is None else _env_int(db_raw, name="db"),
            password=base.password if password is None else password,
            username=base.username if username is None else username,
            socket_timeout=(
                base.socket_timeout
                if timeout_raw is None
                else _env_float(timeout_raw, name="socket_timeout")
            ),
        )

    @property
    def has_password(self) -> bool:
        return bool(self.password)

    @property
    def is_tls(self) -> bool:
        return self.scheme == "rediss"

    @property
    def url(self) -> str:
        """Return a password-redacted URL safe for logs."""

        return self.redacted_url()

    def _render_url(self, *, redact: bool) -> str:
        host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        userinfo = ""
        if self.username is not None:
            userinfo = quote(self.username, safe="")
            if self.has_password:
                userinfo += ":***" if redact else ":" + quote(self.password, safe="")
            userinfo += "@"
        elif self.has_password:
            userinfo = ":***@" if redact else ":" + quote(self.password, safe="") + "@"
        return f"{self.scheme}://{userinfo}{host}:{self.port}/{self.db}"

    def redacted_url(self) -> str:
        return self._render_url(redact=True)

    def dsn(self) -> str:
        """Alias for :meth:`redacted_url` matching the PostgreSQL adapter."""

        return self.redacted_url()

    def connection_url(self) -> str:
        """Return the real URL including credentials for a driver."""

        return self._render_url(redact=False)

    raw_url = connection_url

    def __repr__(self) -> str:
        return (
            "RedisConfig("
            f"scheme={self.scheme!r}, host={self.host!r}, port={self.port!r}, "
            f"db={self.db!r}, username={self.username!r}, "
            f"password={'***' if self.has_password else ''!r}, "
            f"socket_timeout={self.socket_timeout!r})"
        )


def _env_int(raw: str, *, name: str) -> int:
    try:
        return int(raw)
    except ValueError as exc:
        raise RedisValidationError(
            f"Environment variable for {name} must be an integer",
            details={"field": name, "value": raw},
        ) from exc


def _env_float(raw: str, *, name: str) -> float:
    try:
        return float(raw)
    except ValueError as exc:
        raise RedisValidationError(
            f"Environment variable for {name} must be a number",
            details={"field": name, "value": raw},
        ) from exc


def validate_key_segment(value: object, *, field_name: str = "segment") -> str:
    """Validate one colon-delimited namespace/key segment."""

    segment = _validate_text(value, field_name=field_name)
    if not _SEGMENT_PATTERN.fullmatch(segment):
        raise RedisValidationError(
            f"{field_name} contains invalid characters",
            details={
                "field": field_name,
                "value": segment,
                "allowed": "ASCII letters, digits, '.', '_' and '-'",
            },
        )
    return segment


def build_key(namespace: str, domain: str, identifier: str) -> str:
    """Build and validate ``namespace:domain:identifier``."""

    parts = (
        validate_key_segment(namespace, field_name="namespace"),
        validate_key_segment(domain, field_name="domain"),
        validate_key_segment(identifier, field_name="identifier"),
    )
    return ":".join(parts)


build_redis_key = build_key


class RedisNamespace:
    """Reusable validated namespace for Redis keys and channels."""

    __slots__ = ("_namespace",)

    def __init__(self, namespace: str = "flowforge") -> None:
        self._namespace = validate_key_segment(namespace, field_name="namespace")

    @property
    def namespace(self) -> str:
        return self._namespace

    def key(self, domain: str, identifier: str) -> str:
        return build_key(self._namespace, domain, identifier)

    def build(self, domain: str, identifier: str) -> str:
        return self.key(domain, identifier)

    def __repr__(self) -> str:
        return f"RedisNamespace({self._namespace!r})"


__all__ = [
    "DEFAULT_REDIS_DB",
    "DEFAULT_REDIS_ENV_PREFIX",
    "DEFAULT_REDIS_PORT",
    "DEFAULT_REDIS_URL",
    "DEFAULT_SOCKET_TIMEOUT",
    "RedisClient",
    "RedisConfig",
    "RedisNamespace",
    "VALID_REDIS_SCHEMES",
    "build_key",
    "build_redis_key",
    "validate_key_segment",
]

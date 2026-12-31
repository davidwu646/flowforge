"""Configuration and environment loading for the PostgreSQL adapter."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from urllib.parse import quote

from ..domain.errors import ValidationError

DEFAULT_ENV_PREFIX = "FLOWFORGE_PG_"
VALID_SSLMODES = frozenset(
    {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}
)


def _require_text(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(
            f"PostgresConfig.{field_name} must be a non-empty string",
            details={"field": field_name, "value": repr(value)},
        )
    return value


def _positive_int(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValidationError(
            f"PostgresConfig.{field_name} must be a positive integer",
            details={"field": field_name, "value": repr(value)},
        )
    return value


def _positive_float(value: object, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(
            f"PostgresConfig.{field_name} must be a positive number",
            details={"field": field_name, "value": repr(value)},
        )
    result = float(value)
    if not isfinite(result) or result <= 0:
        raise ValidationError(
            f"PostgresConfig.{field_name} must be a positive finite number",
            details={"field": field_name, "value": repr(value)},
        )
    return result


@dataclass(frozen=True, slots=True)
class PostgresConfig:
    """Immutable PostgreSQL connection settings without driver dependencies."""

    host: str = "localhost"
    port: int = 5432
    dbname: str = "flowforge"
    user: str = "flowforge"
    password: str = ""
    sslmode: str = "prefer"
    pool_size: int = 10
    pool_timeout: float = 5.0
    statement_timeout_ms: int = 30_000

    def __post_init__(self) -> None:
        _require_text(self.host, field_name="host")
        if isinstance(self.port, bool) or not isinstance(self.port, int) or not 1 <= self.port <= 65535:
            raise ValidationError(
                "PostgresConfig.port must be between 1 and 65535",
                details={"field": "port", "value": repr(self.port)},
            )
        _require_text(self.dbname, field_name="dbname")
        _require_text(self.user, field_name="user")
        if not isinstance(self.password, str):
            raise ValidationError(
                "PostgresConfig.password must be a string",
                details={"field": "password", "value_type": type(self.password).__name__},
            )
        if self.sslmode not in VALID_SSLMODES:
            raise ValidationError(
                "PostgresConfig.sslmode is invalid",
                details={"field": "sslmode", "value": self.sslmode},
            )
        _positive_int(self.pool_size, field_name="pool_size")
        _positive_float(self.pool_timeout, field_name="pool_timeout")
        _positive_int(self.statement_timeout_ms, field_name="statement_timeout_ms")

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        prefix: str = DEFAULT_ENV_PREFIX,
    ) -> PostgresConfig:
        """Load configuration from environment variables with *prefix*."""

        source = os.environ if env is None else env
        if not isinstance(source, Mapping):
            raise ValidationError("env must be a mapping")
        if not isinstance(prefix, str) or not prefix:
            raise ValidationError("prefix must be a non-empty string")

        def get(name: str) -> str | None:
            candidates = (
                prefix + name,
                prefix + name.upper(),
                prefix.upper() + name.upper(),
                prefix.lower() + name.upper(),
            )
            for key in candidates:
                value = source.get(key)
                if value is not None:
                    return value
            return None

        defaults = cls()
        host = get("host")
        dbname = get("dbname")
        user = get("user")
        password = get("password")
        sslmode = get("sslmode")
        return cls(
            host=defaults.host if host is None else host,
            port=_env_int(get("port"), default=defaults.port, name="port"),
            dbname=defaults.dbname if dbname is None else dbname,
            user=defaults.user if user is None else user,
            password=defaults.password if password is None else password,
            sslmode=defaults.sslmode if sslmode is None else sslmode,
            pool_size=_env_int(get("pool_size"), default=defaults.pool_size, name="pool_size"),
            pool_timeout=_env_float(
                get("pool_timeout"), default=defaults.pool_timeout, name="pool_timeout"
            ),
            statement_timeout_ms=_env_int(
                get("statement_timeout_ms"),
                default=defaults.statement_timeout_ms,
                name="statement_timeout_ms",
            ),
        )

    @property
    def has_password(self) -> bool:
        return bool(self.password)

    def _uri(self, *, password: str | None, redacted: bool = False) -> str:
        host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        userinfo = quote(self.user, safe="")
        if redacted:
            userinfo += ":***"
        elif password is not None:
            userinfo += ":" + quote(password, safe="")
        return (
            f"postgresql://{userinfo}@{host}:{self.port}/"
            f"{quote(self.dbname, safe='')}?sslmode={quote(self.sslmode, safe='')}"
        )

    def dsn(self) -> str:
        """Return a password-redacted connection URI safe for logs."""

        return self._uri(password=None, redacted=self.has_password)

    redacted_dsn = dsn

    def connection_dsn(self) -> str:
        """Return the real connection URI including the configured password."""

        return self._uri(password=self.password if self.has_password else None)

    raw_dsn = connection_dsn
    real_dsn = connection_dsn

    def __repr__(self) -> str:
        password = "'***'" if self.password else "''"
        return (
            "PostgresConfig("
            f"host={self.host!r}, port={self.port!r}, dbname={self.dbname!r}, "
            f"user={self.user!r}, password={password}, sslmode={self.sslmode!r}, "
            f"pool_size={self.pool_size!r}, pool_timeout={self.pool_timeout!r}, "
            f"statement_timeout_ms={self.statement_timeout_ms!r})"
        )


def _env_int(value: str | None, *, default: int, name: str) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ValidationError(
            f"Environment variable for {name} must be an integer",
            details={"field": name, "value": value},
        ) from exc


def _env_float(value: str | None, *, default: float, name: str) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except ValueError as exc:
        raise ValidationError(
            f"Environment variable for {name} must be a number",
            details={"field": name, "value": value},
        ) from exc


__all__ = ["DEFAULT_ENV_PREFIX", "PostgresConfig", "VALID_SSLMODES"]

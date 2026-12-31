"""Application settings loading, validation, and secret redaction."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_ALLOWED_LOG_LEVELS = frozenset(
    {"DEBUG", "INFO", "WARNING", "WARN", "ERROR", "CRITICAL"}
)
_DATABASE_SCHEMES = frozenset({"sqlite", "postgres", "postgresql", "mysql", "mariadb"})
_REDIS_SCHEMES = frozenset({"redis", "rediss", "unix"})
_PROD_PROFILES = frozenset({"prod", "production"})
_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SCHEME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*$")
_ENV_REF_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _url_scheme(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if "://" not in raw:
        return None
    scheme = raw.split("://", 1)[0]
    if not _SCHEME_PATTERN.match(scheme):
        return None
    return scheme.lower()


def _scheme_family(value: object) -> str | None:
    scheme = _url_scheme(value)
    if scheme is None:
        return None
    return scheme.split("+", 1)[0]


def _redact_url_password(value: str) -> str:
    if not value:
        return value
    rebuilt = value
    try:
        parts = urlsplit(value)
    except ValueError:
        parts = None
    if parts is not None and parts.password is not None and "@" in parts.netloc:
        userinfo, hostinfo = parts.netloc.rsplit("@", 1)
        username = userinfo.split(":", 1)[0]
        rebuilt = urlunsplit(
            (parts.scheme, f"{username}:***@{hostinfo}", parts.path, parts.query, parts.fragment)
        )
    return re.sub(r"(?i)([?&](?:password|passwd|pwd)=)[^&#]*", r"\1***", rebuilt)


def _expand_variables(value: str, defined: Mapping[str, str]) -> str:
    return _ENV_REF_PATTERN.sub(
        lambda match: defined.get(match.group(1), match.group(0)), value
    )


def _parse_quoted_value(raw: str, line_number: int) -> tuple[str, str]:
    quote = raw[0]
    result: list[str] = []
    index = 1
    while index < len(raw):
        char = raw[index]
        if char == quote:
            return "".join(result), raw[index + 1 :]
        if char == "\\" and quote == '"':
            if index + 1 >= len(raw):
                raise ValueError(f"invalid dotenv line {line_number}: unterminated quote")
            escaped = raw[index + 1]
            result.append(
                {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}.get(
                    escaped, "\\" + escaped
                )
            )
            index += 2
            continue
        result.append(char)
        index += 1
    raise ValueError(f"invalid dotenv line {line_number}: unterminated quote")


def parse_dotenv(text: str) -> dict[str, str]:
    """Parse dotenv text without touching the process environment."""

    if not isinstance(text, str):
        raise TypeError("dotenv text must be a string")
    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(text.lstrip("\ufeff").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export") and (len(line) == 6 or line[6].isspace()):
            line = line[6:].lstrip()
        if "=" not in line:
            raise ValueError(f"invalid dotenv line {line_number}: missing '='")
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not _KEY_PATTERN.match(key):
            raise ValueError(f"invalid dotenv line {line_number}: invalid variable name")
        raw_value = raw_value.lstrip()
        if not raw_value:
            value = ""
        elif raw_value[0] in {"'", '"'}:
            quote = raw_value[0]
            value, rest = _parse_quoted_value(raw_value, line_number)
            rest = rest.strip()
            if rest and not rest.startswith("#"):
                raise ValueError(
                    f"invalid dotenv line {line_number}: unexpected text after quote"
                )
            if quote == '"':
                value = _expand_variables(value, values)
        else:
            if raw_value.startswith("#"):
                value = ""
            else:
                comment = re.search(r"\s+#", raw_value)
                if comment is not None:
                    raw_value = raw_value[: comment.start()]
                value = _expand_variables(raw_value.rstrip(), values)
        values[key] = value
    return values


def _to_int(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{name} must be an integer")
        return int(value)
    if isinstance(value, str):
        raw = value.strip()
        if raw:
            try:
                return int(raw, 10)
            except ValueError as exc:
                raise ValueError(f"{name} must be an integer") from exc
    raise ValueError(f"{name} must be an integer")


def _to_float(value: object, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number")
    if isinstance(value, (int, float)):
        result = float(value)
    elif isinstance(value, str) and value.strip():
        try:
            result = float(value.strip())
        except ValueError as exc:
            raise ValueError(f"{name} must be a number") from exc
    else:
        raise ValueError(f"{name} must be a number")
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _parse_scalar(raw: str) -> object:
    value = raw.strip()
    lowered = value.lower()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    try:
        return int(value, 10)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        return value


def _parse_feature_flags(value: object) -> dict[str, object]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str):
        raise ValueError("feature_flags must be a mapping or string")
    raw = value.strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("feature_flags must contain valid JSON") from exc
        if not isinstance(parsed, dict):
            raise ValueError("feature_flags must be a mapping or string")
        return parsed
    result: dict[str, object] = {}
    for pair in raw.split(","):
        item = pair.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError("feature_flags entries must use key=value")
        key, scalar = item.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError("feature_flags keys must not be empty")
        result[key] = _parse_scalar(scalar)
    return result


@dataclass(frozen=True, init=False)
class AppSettings:
    """Immutable application configuration."""

    host: str = "127.0.0.1"
    port: int = 8000
    workers: int = 1
    log_level: str = "INFO"
    database_url: str = "sqlite:///flowforge.db"
    redis_url: str = ""
    secret_key: str = ""
    feature_flags: dict[str, object] = field(default_factory=dict)
    request_timeout: float = 30.0
    max_request_body: int = 10 * 1024 * 1024
    profile: str = "dev"

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8000,
        workers: int = 1,
        log_level: str = "INFO",
        database_url: str = "sqlite:///flowforge.db",
        redis_url: str = "",
        secret_key: str = "",
        feature_flags: Mapping[str, object] | None = None,
        request_timeout: float = 30.0,
        max_request_body: int = 10 * 1024 * 1024,
        profile: str = "dev",
        **aliases: object,
    ) -> None:
        if "environment" in aliases:
            profile = str(aliases.pop("environment"))
        if "env" in aliases:
            profile = str(aliases.pop("env"))
        if aliases:
            unexpected = ", ".join(sorted(aliases))
            raise TypeError(f"unexpected AppSettings arguments: {unexpected}")
        if feature_flags is None:
            flags: dict[str, object] = {}
        elif isinstance(feature_flags, Mapping):
            flags = dict(feature_flags)
        else:
            raise TypeError("feature_flags must be a mapping")
        object.__setattr__(self, "host", host)
        object.__setattr__(self, "port", port)
        object.__setattr__(self, "workers", workers)
        object.__setattr__(self, "log_level", log_level)
        object.__setattr__(self, "database_url", database_url)
        object.__setattr__(self, "redis_url", redis_url)
        object.__setattr__(self, "secret_key", secret_key)
        object.__setattr__(self, "feature_flags", flags)
        object.__setattr__(self, "request_timeout", request_timeout)
        object.__setattr__(self, "max_request_body", max_request_body)
        object.__setattr__(self, "profile", profile)

    @classmethod
    def from_env(
        cls, env: Mapping[str, object], prefix: str = "FLOWFORGE_"
    ) -> "AppSettings":
        if not isinstance(env, Mapping):
            raise TypeError("env must be a mapping")
        if not isinstance(prefix, str):
            raise TypeError("prefix must be a string")
        normalized: dict[str, object] = {}
        for key, value in env.items():
            if not isinstance(key, str):
                continue
            if prefix and not key.startswith(prefix):
                continue
            normalized[key[len(prefix) :].upper()] = value

        env_fields = {
            "HOST": "host",
            "PORT": "port",
            "WORKERS": "workers",
            "LOG_LEVEL": "log_level",
            "DATABASE_URL": "database_url",
            "REDIS_URL": "redis_url",
            "SECRET_KEY": "secret_key",
            "FEATURE_FLAGS": "feature_flags",
            "REQUEST_TIMEOUT": "request_timeout",
            "MAX_REQUEST_BODY": "max_request_body",
        }
        payload: dict[str, object] = {}
        for env_name, field_name in env_fields.items():
            if env_name in normalized:
                payload[field_name] = normalized[env_name]
        if "REQUEST_TIMEOUT_SECONDS" in normalized and "request_timeout" not in payload:
            payload["request_timeout"] = normalized["REQUEST_TIMEOUT_SECONDS"]
        if "MAX_BODY_BYTES" in normalized and "max_request_body" not in payload:
            payload["max_request_body"] = normalized["MAX_BODY_BYTES"]
        if "PROFILE" in normalized:
            payload["profile"] = normalized["PROFILE"]
        elif "ENVIRONMENT" in normalized:
            payload["profile"] = normalized["ENVIRONMENT"]
        elif "ENV" in normalized:
            payload["profile"] = normalized["ENV"]
        return cls.from_dict(payload)

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "AppSettings":
        if not isinstance(data, Mapping):
            raise TypeError("settings data must be a mapping")
        known_fields = {item.name for item in fields(cls)}
        payload: dict[str, object] = {}
        for key, value in data.items():
            if key in known_fields and value is not None:
                payload[key] = value
        if "profile" not in payload:
            for alias in ("environment", "env"):
                if data.get(alias) is not None:
                    payload["profile"] = data[alias]
                    break

        conversions = {
            "port": _to_int,
            "workers": _to_int,
            "max_request_body": _to_int,
            "request_timeout": _to_float,
        }
        for name, converter in conversions.items():
            if name in payload:
                payload[name] = converter(payload[name], name)
        if "feature_flags" in payload:
            payload["feature_flags"] = _parse_feature_flags(payload["feature_flags"])
        for name in ("host", "log_level", "database_url", "redis_url", "secret_key", "profile"):
            if name in payload and not isinstance(payload[name], str):
                payload[name] = str(payload[name])
        return cls(**payload)

    def validate(self) -> tuple[str, ...]:
        issues: list[str] = []

        if (
            isinstance(self.port, bool)
            or not isinstance(self.port, int)
            or not 1 <= self.port <= 65535
        ):
            issues.append("port must be an integer between 1 and 65535")
        if (
            isinstance(self.workers, bool)
            or not isinstance(self.workers, int)
            or self.workers < 1
        ):
            issues.append("workers must be an integer >= 1")
        if (
            not isinstance(self.log_level, str)
            or self.log_level.strip().upper() not in _ALLOWED_LOG_LEVELS
        ):
            issues.append(
                "log_level must be one of DEBUG, INFO, WARNING, ERROR, CRITICAL"
            )

        is_prod = (
            isinstance(self.profile, str)
            and self.profile.strip().lower() in _PROD_PROFILES
        )
        if is_prod and (not isinstance(self.secret_key, str) or len(self.secret_key) < 32):
            issues.append("secret_key must be at least 32 characters in prod")

        db_family = _scheme_family(self.database_url)
        if db_family not in _DATABASE_SCHEMES:
            issues.append(
                "database_url must use a supported scheme: sqlite, postgres, postgresql, mysql, or mariadb"
            )
        if self.redis_url and _scheme_family(self.redis_url) not in _REDIS_SCHEMES:
            issues.append("redis_url must use redis://, rediss://, or unix://")
        if (
            isinstance(self.request_timeout, bool)
            or not isinstance(self.request_timeout, (int, float))
            or not math.isfinite(float(self.request_timeout))
            or self.request_timeout <= 0
        ):
            issues.append("request_timeout must be greater than 0")
        if (
            isinstance(self.max_request_body, bool)
            or not isinstance(self.max_request_body, int)
            or self.max_request_body <= 0
        ):
            issues.append("max_request_body must be an integer greater than 0")

        return tuple(issues)

    def redacted(self) -> dict[str, object]:
        data = asdict(self)
        data["secret_key"] = "***" if self.secret_key else ""
        data["database_url"] = _redact_url_password(self.database_url)
        data["redis_url"] = _redact_url_password(self.redis_url)
        return data

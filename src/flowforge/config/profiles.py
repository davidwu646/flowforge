"""Deployment profile presets, merging, and production warnings."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from urllib.parse import parse_qs, urlsplit

from .settings import AppSettings

_DEFAULT_SETTINGS = AppSettings()
_PROFILE_ALIASES = {
    "dev": "dev",
    "development": "dev",
    "test": "test",
    "testing": "test",
    "prod": "prod",
    "production": "prod",
}
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_SECURE_SSL_MODES = frozenset({"require", "verify-ca", "verify-full", "required", "verify_ca", "verify_identity"})


DEV_PROFILE: dict[str, object] = {
    "profile": "dev",
    "host": "127.0.0.1",
    "port": 8000,
    "workers": 1,
    "log_level": "DEBUG",
    "database_url": "sqlite:///flowforge-dev.db",
    "redis_url": "redis://localhost:6379/0",
    "secret_key": "",
    "feature_flags": {},
    "request_timeout": 30.0,
    "max_request_body": 10 * 1024 * 1024,
}

TEST_PROFILE: dict[str, object] = {
    "profile": "test",
    "host": "127.0.0.1",
    "port": 8001,
    "workers": 1,
    "log_level": "WARNING",
    "database_url": "sqlite:///:memory:",
    "redis_url": "",
    "secret_key": "test-secret-key-not-for-production",
    "feature_flags": {},
    "request_timeout": 5.0,
    "max_request_body": 1024 * 1024,
}

PROD_PROFILE: dict[str, object] = {
    "profile": "prod",
    "host": "0.0.0.0",
    "port": 8000,
    "workers": 4,
    "log_level": "INFO",
    "database_url": "postgresql://flowforge:${POSTGRES_PASSWORD}@postgres:5432/flowforge",
    "redis_url": "redis://redis:6379/0",
    "secret_key": "",
    "feature_flags": {},
    "request_timeout": 30.0,
    "max_request_body": 10 * 1024 * 1024,
}

PROFILES: dict[str, dict[str, object]] = {
    "dev": DEV_PROFILE,
    "test": TEST_PROFILE,
    "prod": PROD_PROFILE,
}
PROFILE_PRESETS = PROFILES


def apply_profile(
    settings_dict: Mapping[str, object] | None, profile: str
) -> dict[str, object]:
    """Merge a profile preset with explicit settings; explicit values win."""

    if not isinstance(profile, str):
        raise ValueError("profile must be a string")
    normalized = _PROFILE_ALIASES.get(profile.strip().lower())
    if normalized is None:
        raise ValueError(f"unknown profile: {profile!r}")
    if settings_dict is None:
        explicit: Mapping[str, object] = {}
    elif isinstance(settings_dict, Mapping):
        explicit = settings_dict
    else:
        raise TypeError("settings_dict must be a mapping")
    merged = deepcopy(PROFILES[normalized])
    for key, value in explicit.items():
        merged[key] = deepcopy(value)
    merged["profile"] = normalized
    return merged


def _get_setting(settings: AppSettings | Mapping[str, object], name: str) -> object:
    if isinstance(settings, Mapping):
        return settings.get(name, getattr(_DEFAULT_SETTINGS, name))
    return getattr(settings, name, getattr(_DEFAULT_SETTINGS, name))


def _query_options(url: str) -> dict[str, str]:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return {}
    return {
        key.lower(): values[-1].strip().lower()
        for key, values in parse_qs(parsed.query, keep_blank_values=True).items()
        if values
    }


def _database_ssl_enabled(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return True
    try:
        family = urlsplit(url).scheme.lower().split("+", 1)[0]
    except ValueError:
        return False
    if family == "sqlite":
        return True
    query = _query_options(url)
    if family in {"postgres", "postgresql"}:
        return query.get("sslmode") in _SECURE_SSL_MODES or query.get("ssl") in _TRUE_VALUES
    if family in {"mysql", "mariadb"}:
        return (
            query.get("ssl-mode") in _SECURE_SSL_MODES
            or query.get("sslmode") in _SECURE_SSL_MODES
            or query.get("ssl") in _TRUE_VALUES
        )
    return False


def _redis_ssl_enabled(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return True
    try:
        scheme = urlsplit(url).scheme.lower().split("+", 1)[0]
    except ValueError:
        return False
    if scheme == "unix":
        return True
    return scheme == "rediss" or _query_options(url).get("ssl") in _TRUE_VALUES


def prod_warnings(settings: AppSettings | Mapping[str, object]) -> tuple[str, ...]:
    """Return production hardening warnings without mutating settings."""

    warnings: list[str] = []
    log_level = _get_setting(settings, "log_level")
    if isinstance(log_level, str) and log_level.strip().upper() == "DEBUG":
        warnings.append("log_level=DEBUG should not be used in production")

    secret_key = _get_setting(settings, "secret_key")
    if not isinstance(secret_key, str) or len(secret_key) < 32:
        warnings.append("secret_key is missing or shorter than 32 characters")

    database_url = _get_setting(settings, "database_url")
    redis_url = _get_setting(settings, "redis_url")
    insecure_targets: list[str] = []
    if isinstance(database_url, str) and not _database_ssl_enabled(database_url):
        insecure_targets.append("database")
    if isinstance(redis_url, str) and redis_url and not _redis_ssl_enabled(redis_url):
        insecure_targets.append("Redis")
    if insecure_targets:
        warnings.append(
            "SSL/TLS is not enabled for " + " and ".join(insecure_targets) + " connections"
        )

    workers = _get_setting(settings, "workers")
    if isinstance(workers, bool):
        workers = None
    try:
        worker_count = int(workers)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        worker_count = None
    if worker_count == 1:
        warnings.append("workers=1 is not recommended in production")

    return tuple(warnings)

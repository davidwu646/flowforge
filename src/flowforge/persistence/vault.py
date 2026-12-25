"""Secret vault adapters and safe ``secret://`` reference resolution."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

from .errors import SecretNotFoundError, SecretResolutionError
from .protocols import SecretVault

SECRET_REFERENCE_PREFIX = "secret://"
_SECRET_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


def _validate_secret_name(name: object) -> str:
    if not isinstance(name, str) or _SECRET_NAME_PATTERN.fullmatch(name) is None:
        raise SecretResolutionError(reason="invalid_reference")
    return name


class EnvSecretVault:
    """Secret vault backed by environment variables.

    By default the reference name is used directly as the environment variable
    name. An optional prefix (for example ``FLOWFORGE_SECRET_``) can be supplied.
    Secret values are never included in reprs or exceptions.
    """

    __slots__ = ("_environ", "_prefix")

    def __init__(
        self,
        environ: Mapping[str, str] | None = None,
        *,
        prefix: str = "",
    ) -> None:
        self._environ = os.environ if environ is None else environ
        self._prefix = prefix

    def get(self, name: str) -> str:
        normalized = _validate_secret_name(name)
        key = f"{self._prefix}{normalized}"
        try:
            value = self._environ[key]
        except KeyError:
            raise SecretNotFoundError(normalized) from None
        if not isinstance(value, str):
            raise SecretNotFoundError(normalized)
        return value

    def __repr__(self) -> str:
        return f"EnvSecretVault(prefix={self._prefix!r})"


class InMemorySecretVault:
    """In-memory test vault whose repr and errors redact secret values."""

    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, str] | None = None) -> None:
        copied: dict[str, str] = {}
        for name, value in (values or {}).items():
            normalized = _validate_secret_name(name)
            if not isinstance(value, str):
                raise TypeError("secret values must be strings")
            copied[normalized] = value
        self._values = copied

    def get(self, name: str) -> str:
        normalized = _validate_secret_name(name)
        try:
            return self._values[normalized]
        except KeyError:
            raise SecretNotFoundError(normalized) from None

    def set(self, name: str, value: str) -> None:
        normalized = _validate_secret_name(name)
        if not isinstance(value, str):
            raise TypeError("secret values must be strings")
        self._values[normalized] = value

    def delete(self, name: str) -> bool:
        normalized = _validate_secret_name(name)
        return self._values.pop(normalized, None) is not None

    def __repr__(self) -> str:
        return f"InMemorySecretVault(keys={sorted(self._values)!r})"


def resolve_secret_reference(reference: str, vault: SecretVault) -> str:
    """Resolve an exact ``secret://name`` reference through a vault.

    Error messages only contain the non-secret reference name, never a value.
    """

    if not isinstance(reference, str) or not reference.startswith(
        SECRET_REFERENCE_PREFIX
    ):
        raise SecretResolutionError(reason="unsupported_reference")
    name = reference[len(SECRET_REFERENCE_PREFIX) :]
    normalized = _validate_secret_name(name)
    return vault.get(normalized)


def resolve_config_secrets(config: Mapping[str, Any], vault: SecretVault) -> dict[str, Any]:
    """Recursively resolve ``secret://name`` strings in node configuration."""

    if not isinstance(config, Mapping):
        raise SecretResolutionError(reason="config_must_be_mapping")

    def resolve(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {str(key): resolve(nested) for key, nested in value.items()}
        if isinstance(value, tuple):
            return tuple(resolve(item) for item in value)
        if isinstance(value, list):
            return [resolve(item) for item in value]
        if isinstance(value, str) and value.startswith(SECRET_REFERENCE_PREFIX):
            return resolve_secret_reference(value, vault)
        return value

    return resolve(config)


resolve_secret_refs = resolve_config_secrets

__all__ = [
    "EnvSecretVault",
    "InMemorySecretVault",
    "SECRET_REFERENCE_PREFIX",
    "SecretVault",
    "resolve_config_secrets",
    "resolve_secret_reference",
    "resolve_secret_refs",
]

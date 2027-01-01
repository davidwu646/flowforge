"""In-memory webhook signing-secret storage."""

from __future__ import annotations

import threading
from collections.abc import Mapping

from ._validation import validate_identifier, validate_secret
from .errors import SecretNotFoundError, WebhookValidationError


class InMemorySecretStore:
    """Small mutable secret store whose repr exposes IDs but never values."""

    def __init__(self, values: Mapping[str, str] | None = None) -> None:
        self._lock = threading.RLock()
        self._values: dict[str, str] = {}
        if values is not None:
            if not isinstance(values, Mapping):
                raise WebhookValidationError(
                    "secret store must be a mapping",
                    field="secret_store",
                    reason="invalid_secret_store",
                )
            for secret_id, secret in values.items():
                self.set(secret_id, secret)

    def get(self, secret_id: str) -> str:
        if not isinstance(secret_id, str) or not secret_id:
            raise SecretNotFoundError(secret_id)
        with self._lock:
            try:
                return self._values[secret_id]
            except KeyError:
                raise SecretNotFoundError(secret_id) from None

    def set(self, secret_id: str, secret: str) -> None:
        normalized_id = validate_identifier(secret_id, field_name="secret_id")
        normalized_secret = validate_secret(secret, field_name="secret")
        with self._lock:
            self._values[normalized_id] = normalized_secret

    put = set

    def delete(self, secret_id: str) -> bool:
        with self._lock:
            return self._values.pop(secret_id, None) is not None

    def contains(self, secret_id: str) -> bool:
        with self._lock:
            return secret_id in self._values

    __contains__ = contains

    def ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._values))

    def __len__(self) -> int:
        with self._lock:
            return len(self._values)

    def __repr__(self) -> str:
        return f"InMemorySecretStore(ids={list(self.ids())!r})"


__all__ = ["InMemorySecretStore"]

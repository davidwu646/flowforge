"""Integrity helpers for FlowForge plugin manifests and package files."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

_SHA256_HEX_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")


class IntegrityError(ValueError):
    """Raised when plugin integrity data cannot be canonicalized or validated."""


@dataclass(frozen=True, slots=True)
class IntegrityReport:
    """Result of comparing an expected digest with an actual digest."""

    ok: bool
    expected: str | None = None
    actual: str | None = None
    errors: tuple[str, ...] = field(default_factory=tuple)

    def __bool__(self) -> bool:
        """Allow callers to use a report directly in boolean checks."""
        return self.ok


def _normalize_json_value(value: Any, *, path: str, seen: set[int]) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise IntegrityError(
                f"JSON value at {path} must be finite, got {value!r}"
            )
        return value
    if isinstance(value, Mapping):
        marker = id(value)
        if marker in seen:
            raise IntegrityError(f"Cyclic mapping detected at {path}")
        seen.add(marker)
        try:
            normalized: dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise IntegrityError(
                        f"JSON object key at {path} must be a string, "
                        f"got {type(key).__name__}"
                    )
                normalized[key] = _normalize_json_value(
                    item,
                    path=f"{path}[{key!r}]",
                    seen=seen,
                )
            return normalized
        finally:
            seen.remove(marker)
    if isinstance(value, (list, tuple)):
        marker = id(value)
        if marker in seen:
            raise IntegrityError(f"Cyclic sequence detected at {path}")
        seen.add(marker)
        try:
            return [
                _normalize_json_value(
                    item,
                    path=f"{path}[{index}]",
                    seen=seen,
                )
                for index, item in enumerate(value)
            ]
        finally:
            seen.remove(marker)
    raise IntegrityError(
        f"JSON value at {path} has unsupported type {type(value).__name__}"
    )


def canonical_json_dumps(manifest_dict: Mapping[str, Any]) -> str:
    """Serialize a manifest mapping as deterministic, compact canonical JSON."""
    if not isinstance(manifest_dict, Mapping):
        raise IntegrityError(
            "Manifest must be a mapping, "
            f"got {type(manifest_dict).__name__}"
        )
    normalized = _normalize_json_value(manifest_dict, path="$", seen=set())
    try:
        return json.dumps(
            normalized,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise IntegrityError(f"Manifest could not be serialized as JSON: {exc}") from exc


def canonical_json(manifest_dict: Mapping[str, Any]) -> str:
    """Alias for :func:`canonical_json_dumps`."""
    return canonical_json_dumps(manifest_dict)


def canonical_json_bytes(manifest_dict: Mapping[str, Any]) -> bytes:
    """Return the UTF-8 encoded canonical JSON representation of a manifest."""
    return canonical_json_dumps(manifest_dict).encode("utf-8")


def compute_digest(manifest_dict: Mapping[str, Any]) -> str:
    """Compute the lowercase SHA-256 hex digest of a manifest."""
    return hashlib.sha256(canonical_json_bytes(manifest_dict)).hexdigest()


def _normalize_digest(digest: str, *, field_name: str = "digest") -> str:
    if not isinstance(digest, str):
        raise IntegrityError(
            f"{field_name} must be a SHA-256 hex string, "
            f"got {type(digest).__name__}"
        )
    if _SHA256_HEX_PATTERN.fullmatch(digest) is None:
        raise IntegrityError(
            f"{field_name} must be exactly 64 hexadecimal characters"
        )
    return digest.lower()


def _validate_relative_path(path: str) -> str:
    if not isinstance(path, str):
        raise IntegrityError(
            f"Package file path must be a string, got {type(path).__name__}"
        )
    if not path:
        raise IntegrityError("Package file path must not be empty")
    if "\x00" in path:
        raise IntegrityError("Package file path must not contain NUL bytes")
    if "\\" in path:
        raise IntegrityError(
            f"Package file path must use forward slashes: {path!r}"
        )
    if path.startswith("/") or PurePosixPath(path).is_absolute():
        raise IntegrityError(f"Package file path must be relative: {path!r}")
    windows_path = PureWindowsPath(path)
    if windows_path.is_absolute() or windows_path.drive:
        raise IntegrityError(f"Package file path must be relative: {path!r}")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise IntegrityError(
            f"Package file path contains an invalid segment: {path!r}"
        )
    return path


def compute_files_digest(files: Mapping[str, bytes]) -> str:
    """Hash a non-empty mapping of relative paths to file contents.

    Entries are sorted by path and framed with path/content byte lengths so
    that different file sets cannot produce ambiguous concatenated input.
    """
    if not isinstance(files, Mapping):
        raise IntegrityError(
            f"Package files must be a mapping, got {type(files).__name__}"
        )
    if not files:
        raise IntegrityError("Package file set must not be empty")

    validated: list[tuple[str, bytes]] = []
    for path, content in files.items():
        normalized_path = _validate_relative_path(path)
        if not isinstance(content, bytes):
            raise IntegrityError(
                f"Content for {normalized_path!r} must be bytes, "
                f"got {type(content).__name__}"
            )
        validated.append((normalized_path, content))

    hasher = hashlib.sha256()
    for path, content in sorted(validated, key=lambda item: item[0]):
        path_bytes = path.encode("utf-8")
        hasher.update(len(path_bytes).to_bytes(8, "big"))
        hasher.update(path_bytes)
        hasher.update(len(content).to_bytes(8, "big"))
        hasher.update(content)
    return hasher.hexdigest()


def compute_file_set_digest(files: Mapping[str, bytes]) -> str:
    """Alias for :func:`compute_files_digest`."""
    return compute_files_digest(files)


def verify_digest(
    manifest_dict: Mapping[str, Any],
    expected_digest: str,
    *,
    raise_on_mismatch: bool = False,
) -> IntegrityReport:
    """Compare a manifest digest with an expected SHA-256 hex digest."""
    expected = _normalize_digest(expected_digest, field_name="expected_digest")
    actual = compute_digest(manifest_dict)
    if hmac.compare_digest(actual, expected):
        return IntegrityReport(ok=True, expected=expected, actual=actual)

    message = f"Manifest digest mismatch: expected {expected}, got {actual}"
    if raise_on_mismatch:
        raise IntegrityError(message)
    return IntegrityReport(
        ok=False,
        expected=expected,
        actual=actual,
        errors=(message,),
    )


def verify_files_digest(
    files: Mapping[str, bytes],
    expected_digest: str,
    *,
    raise_on_mismatch: bool = False,
) -> IntegrityReport:
    """Compare a package file-set digest with an expected SHA-256 hex digest."""
    expected = _normalize_digest(expected_digest, field_name="expected_digest")
    actual = compute_files_digest(files)
    if hmac.compare_digest(actual, expected):
        return IntegrityReport(ok=True, expected=expected, actual=actual)

    message = f"Package files digest mismatch: expected {expected}, got {actual}"
    if raise_on_mismatch:
        raise IntegrityError(message)
    return IntegrityReport(
        ok=False,
        expected=expected,
        actual=actual,
        errors=(message,),
    )


def verify_file_set_digest(
    files: Mapping[str, bytes],
    expected_digest: str,
    *,
    raise_on_mismatch: bool = False,
) -> IntegrityReport:
    """Alias for :func:`verify_files_digest`."""
    return verify_files_digest(
        files,
        expected_digest,
        raise_on_mismatch=raise_on_mismatch,
    )


__all__ = [
    "IntegrityError",
    "IntegrityReport",
    "canonical_json",
    "canonical_json_bytes",
    "canonical_json_dumps",
    "compute_digest",
    "compute_file_set_digest",
    "compute_files_digest",
    "verify_digest",
    "verify_file_set_digest",
    "verify_files_digest",
]

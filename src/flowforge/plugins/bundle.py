"""In-memory plugin bundle packing, unpacking, and digest helpers."""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
import zlib
from dataclasses import dataclass
from typing import Any

__all__ = [
    "BundleContents",
    "BundleError",
    "bundle_digest",
    "pack_bundle",
    "unpack_bundle",
]

_MANIFEST_NAME = "manifest.json"
_FIXED_DATE_TIME = (1980, 1, 1, 0, 0, 0)
_DEFAULT_MAX_FILE_BYTES = 10 * 1024 * 1024
_DEFAULT_MAX_TOTAL_BYTES = 50 * 1024 * 1024
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class BundleError(ValueError):
    """Raised when a plugin bundle cannot be packed or unpacked safely."""


@dataclass
class BundleContents:
    """Validated manifest and file contents read from a bundle."""

    manifest: dict[str, Any]
    files: dict[str, bytes]


def _validate_entry_path(path: str) -> None:
    """Reject empty, absolute, non-canonical, or traversal entry paths."""
    if not isinstance(path, str):
        raise BundleError("bundle entry path must be a string")
    if not path:
        raise BundleError("bundle entry path must not be empty")
    if "\x00" in path:
        raise BundleError("bundle entry path must not contain NUL bytes")
    if "\\" in path:
        raise BundleError("bundle entry path must not contain backslashes")
    if path.startswith("/") or _WINDOWS_DRIVE_RE.match(path):
        raise BundleError(f"bundle entry path must be relative: {path!r}")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise BundleError(
            f"bundle entry path contains an unsafe segment: {path!r}"
        )


def _encode_manifest(manifest: dict[str, Any]) -> bytes:
    """Serialize a manifest as compact, key-sorted, strict JSON."""
    try:
        serialized = json.dumps(
            manifest,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise BundleError("manifest must be JSON-serializable") from exc
    return serialized.encode("utf-8")


def _zip_info(name: str) -> zipfile.ZipInfo:
    """Build deterministic ZIP metadata for one bundle entry."""
    info = zipfile.ZipInfo(filename=name, date_time=_FIXED_DATE_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = 0o600 << 16
    return info


def pack_bundle(manifest: dict[str, Any], files: dict[str, bytes]) -> bytes:
    """Pack a manifest and file mapping into a reproducible ZIP byte string.

    The archive contains ``manifest.json`` encoded as compact JSON with sorted
    keys, followed in path-sorted order by every regular file. Entry timestamps
    and ZIP metadata are fixed so identical inputs produce identical bytes.

    Raises ``BundleError`` for non-dictionary inputs, an empty file mapping,
    reserved manifest names, unsafe or non-canonical paths, or file content
    that is not bytes-like.
    """
    if not isinstance(manifest, dict):
        raise BundleError("manifest must be a dict")
    if not isinstance(files, dict):
        raise BundleError("files must be a dict")
    if not files:
        raise BundleError("bundle must contain at least one file")

    normalized_files: dict[str, bytes] = {}
    for path, payload in files.items():
        _validate_entry_path(path)
        if path == _MANIFEST_NAME:
            raise BundleError(f"{_MANIFEST_NAME!r} is reserved for the manifest")
        if not isinstance(payload, (bytes, bytearray, memoryview)):
            raise BundleError(f"contents for {path!r} must be bytes")
        normalized_files[path] = bytes(payload)

    entries: dict[str, bytes] = {_MANIFEST_NAME: _encode_manifest(manifest)}
    entries.update(normalized_files)

    buffer = io.BytesIO()
    with zipfile.ZipFile(
        buffer,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        allowZip64=True,
    ) as archive:
        for path in sorted(entries):
            archive.writestr(_zip_info(path), entries[path])
    return buffer.getvalue()


def _reject_json_constant(value: str) -> Any:
    """Reject non-standard JSON constants such as NaN and Infinity."""
    raise ValueError(f"invalid JSON constant: {value}")


def _parse_manifest(blob: bytes) -> dict[str, Any]:
    """Decode UTF-8 manifest bytes and require a JSON object."""
    try:
        parsed = json.loads(
            blob.decode("utf-8"),
            parse_constant=_reject_json_constant,
        )
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        RecursionError,
    ) as exc:
        raise BundleError(f"{_MANIFEST_NAME} must contain valid JSON") from exc
    if not isinstance(parsed, dict):
        raise BundleError(f"{_MANIFEST_NAME} must contain a JSON object")
    return parsed


def _validate_limit(value: int, name: str) -> None:
    """Ensure a byte limit is a non-negative integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise BundleError(f"{name} must be a non-negative integer")


def unpack_bundle(
    data: bytes,
    max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = _DEFAULT_MAX_TOTAL_BYTES,
) -> BundleContents:
    """Unpack and validate an in-memory plugin ZIP bundle.

    The archive must be a valid ZIP containing a single root ``manifest.json``
    entry whose contents are a JSON object. All entry paths must be safe,
    canonical relative paths. Duplicate entries and encrypted entries are
    rejected. Each uncompressed entry and the combined uncompressed size are
    bounded by ``max_file_bytes`` and ``max_total_bytes`` respectively to guard
    against ZIP bombs.

    Raises ``BundleError`` for any malformed or unsafe bundle.
    """
    _validate_limit(max_file_bytes, "max_file_bytes")
    _validate_limit(max_total_bytes, "max_total_bytes")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise BundleError("bundle data must be bytes")

    manifest_blob: bytes | None = None
    files: dict[str, bytes] = {}
    total_bytes = 0

    try:
        with zipfile.ZipFile(io.BytesIO(bytes(data)), mode="r") as archive:
            infos = archive.infolist()
            seen_names: set[str] = set()
            declared_total = 0

            for info in infos:
                name = getattr(info, "orig_filename", info.filename)
                _validate_entry_path(name)
                if name != info.filename:
                    raise BundleError(
                        f"unsupported bundle entry name: {name!r}"
                    )
                if name in seen_names:
                    raise BundleError(f"duplicate bundle entry: {name!r}")
                seen_names.add(name)

                if info.flag_bits & 0x1:
                    raise BundleError(
                        f"encrypted bundle entry is not supported: {name!r}"
                    )
                if info.file_size > max_file_bytes:
                    raise BundleError(
                        f"bundle entry {name!r} exceeds max_file_bytes"
                    )
                declared_total += info.file_size
                if declared_total > max_total_bytes:
                    raise BundleError("bundle exceeds max_total_bytes")

            for info in infos:
                name = info.filename
                remaining_total = max_total_bytes - total_bytes
                read_cap = min(max_file_bytes, remaining_total)
                with archive.open(info, mode="r") as stream:
                    payload = stream.read(read_cap + 1)

                if len(payload) > max_file_bytes:
                    raise BundleError(
                        f"bundle entry {name!r} exceeds max_file_bytes"
                    )
                if total_bytes + len(payload) > max_total_bytes:
                    raise BundleError("bundle exceeds max_total_bytes")
                if len(payload) != info.file_size:
                    raise BundleError(
                        f"bundle entry {name!r} has inconsistent size"
                    )
                total_bytes += len(payload)

                if name == _MANIFEST_NAME:
                    manifest_blob = payload
                else:
                    files[name] = payload
    except BundleError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        NotImplementedError,
        RuntimeError,
        OSError,
        EOFError,
        ValueError,
        zlib.error,
    ) as exc:
        raise BundleError("bundle is not a valid ZIP archive") from exc

    if manifest_blob is None:
        raise BundleError(f"bundle is missing {_MANIFEST_NAME}")
    return BundleContents(
        manifest=_parse_manifest(manifest_blob),
        files=files,
    )


def bundle_digest(data: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of bundle bytes."""
    return hashlib.sha256(data).hexdigest()

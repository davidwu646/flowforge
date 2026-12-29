"""Safe local filesystem discovery for FlowForge plugin manifests."""

from __future__ import annotations

import errno
import json
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from .errors import PluginError, PluginManifestError
from .manifest import PluginManifest

DEFAULT_MANIFEST_FILENAME = "flowforge-plugin.json"
DEFAULT_MAX_MANIFEST_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class DiscoveredPluginManifest:
    """A validated manifest together with the local file it came from."""

    manifest: PluginManifest
    source_path: Path

    @property
    def path(self) -> Path:
        """Return the manifest source path."""

        return self.source_path

    @property
    def manifest_path(self) -> Path:
        """Return the manifest source path."""

        return self.source_path

    @property
    def directory(self) -> Path:
        """Return the plugin directory containing the manifest."""

        return self.source_path.parent


@dataclass(frozen=True, slots=True)
class PluginManifestDiscoveryError:
    """A structured, non-fatal error found during filesystem discovery."""

    code: str
    message: str
    path: Path
    error_type: str
    directory: Path | None = None
    plugin_name: str | None = None
    field: str | None = None
    reason: str | None = None

    @property
    def kind(self) -> str:
        """Return the stable error category."""

        return self.code

    @property
    def error(self) -> str:
        """Return the human-readable error message."""

        return self.message

    @property
    def source_path(self) -> Path:
        """Return the path at which the error occurred."""

        return self.path

    @property
    def manifest_path(self) -> Path:
        """Return the path at which the error occurred."""

        return self.path

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible structured representation of this error."""

        payload: dict[str, object] = {
            "code": self.code,
            "message": self.message,
            "path": str(self.path),
            "error_type": self.error_type,
        }
        if self.directory is not None:
            payload["directory"] = str(self.directory)
        if self.plugin_name is not None:
            payload["plugin_name"] = self.plugin_name
        if self.field is not None:
            payload["field"] = self.field
        if self.reason is not None:
            payload["reason"] = self.reason
        return payload


@dataclass(frozen=True, slots=True)
class PluginManifestDiscoveryResult:
    """Immutable results of scanning a plugin root for manifest files."""

    discovered: tuple[DiscoveredPluginManifest, ...]
    errors: tuple[PluginManifestDiscoveryError, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "discovered", tuple(self.discovered))
        object.__setattr__(self, "errors", tuple(self.errors))

    @property
    def plugins(self) -> tuple[DiscoveredPluginManifest, ...]:
        """Return the successfully discovered plugin manifests."""

        return self.discovered

    @property
    def ok(self) -> bool:
        """Return whether discovery completed without any errors."""

        return not self.errors


class PluginDiscoveryFailure(PluginError):
    """Raised by strict manifest discovery when any error is recorded."""

    code = "PLUGIN_DISCOVERY_FAILED"

    def __init__(self, result: PluginManifestDiscoveryResult) -> None:
        self.result = result
        self.errors = result.errors
        count = len(result.errors)
        message = f"Plugin manifest discovery failed with {count} error(s)"
        if result.errors:
            first = result.errors[0]
            message = f"{message}: {first.code} at {first.path}: {first.message}"
        super().__init__(
            message,
            details={
                "error_count": count,
                "errors": [error.to_dict() for error in result.errors],
            },
        )


class _ManifestFileRejected(Exception):
    def __init__(self, code: str, message: str, error_type: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.error_type = error_type


def _make_error(
    code: str,
    message: str,
    *,
    path: Path,
    error_type: str,
    directory: Path | None = None,
    plugin_name: str | None = None,
    field: str | None = None,
    reason: str | None = None,
) -> PluginManifestDiscoveryError:
    return PluginManifestDiscoveryError(
        code=code,
        message=message,
        path=path,
        error_type=error_type,
        directory=directory,
        plugin_name=plugin_name,
        field=field,
        reason=reason,
    )


def _validate_manifest_filename(manifest_filename: str) -> str:
    if not isinstance(manifest_filename, str) or not manifest_filename:
        raise ValueError("manifest_filename must be a non-empty string")
    if "\x00" in manifest_filename:
        raise ValueError("manifest_filename must not contain NUL bytes")
    candidate = Path(manifest_filename)
    if (
        candidate.is_absolute()
        or len(candidate.parts) != 1
        or candidate.name != manifest_filename
        or candidate.parts[0] in {".", ".."}
    ):
        raise ValueError(
            "manifest_filename must be a single file name within each plugin directory"
        )
    return manifest_filename


def _validate_max_manifest_bytes(max_manifest_bytes: int) -> int:
    if isinstance(max_manifest_bytes, bool) or not isinstance(max_manifest_bytes, int):
        raise TypeError("max_manifest_bytes must be an integer")
    if max_manifest_bytes < 0:
        raise ValueError("max_manifest_bytes must be non-negative")
    return max_manifest_bytes


def _is_within_root(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _inspect_root(
    root_path: Path,
) -> tuple[Path | None, PluginManifestDiscoveryError | None]:
    try:
        root_stat = root_path.stat()
    except FileNotFoundError as exc:
        return None, _make_error(
            "root_not_found",
            f"Plugin root does not exist: {root_path}",
            path=root_path,
            error_type=type(exc).__name__,
        )
    except OSError as exc:
        return None, _make_error(
            "root_unreadable",
            f"Unable to inspect plugin root {root_path}: {exc}",
            path=root_path,
            error_type=type(exc).__name__,
        )
    if not stat.S_ISDIR(root_stat.st_mode):
        return None, _make_error(
            "root_not_directory",
            f"Plugin root is not a directory: {root_path}",
            path=root_path,
            error_type="NotADirectoryError",
        )
    try:
        resolved_root = root_path.resolve(strict=True)
    except OSError as exc:
        return None, _make_error(
            "root_unreadable",
            f"Unable to resolve plugin root {root_path}: {exc}",
            path=root_path,
            error_type=type(exc).__name__,
        )
    return resolved_root, None


def _read_manifest_bytes(path: Path, *, max_bytes: int) -> bytes:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    file_descriptor = os.open(path, flags)
    try:
        file_stat = os.fstat(file_descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            raise _ManifestFileRejected(
                "manifest_not_regular_file",
                "Plugin manifest path must refer to a regular file",
                "InvalidManifestFileError",
            )
        if file_stat.st_size > max_bytes:
            raise _ManifestFileRejected(
                "manifest_too_large",
                f"Plugin manifest exceeds the {max_bytes}-byte size limit",
                "ManifestSizeError",
            )
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(file_descriptor, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise _ManifestFileRejected(
                "manifest_too_large",
                f"Plugin manifest exceeds the {max_bytes}-byte size limit",
                "ManifestSizeError",
            )
        return data
    finally:
        os.close(file_descriptor)


def _finish_discovery(
    discovered: list[DiscoveredPluginManifest],
    errors: list[PluginManifestDiscoveryError],
    *,
    strict: bool,
) -> PluginManifestDiscoveryResult:
    result = PluginManifestDiscoveryResult(
        discovered=tuple(discovered),
        errors=tuple(errors),
    )
    if strict and result.errors:
        raise PluginDiscoveryFailure(result)
    return result


def discover_plugin_manifests(
    root: str | os.PathLike[str],
    *,
    manifest_filename: str = DEFAULT_MANIFEST_FILENAME,
    max_manifest_bytes: int = DEFAULT_MAX_MANIFEST_BYTES,
    strict: bool = False,
) -> PluginManifestDiscoveryResult:
    """Discover and validate manifests without importing or executing plugins.

    Only immediate child directories of ``root`` are inspected. Directory names
    are processed in sorted order so duplicate resolution and error ordering are
    deterministic. Symbolic-link directories and manifest files are rejected,
    manifest paths must remain inside ``root``, and file reads are bounded by
    ``max_manifest_bytes``.

    Per-plugin failures are collected as structured errors and scanning
    continues. When ``strict`` is true, any collected error causes a
    :class:`PluginDiscoveryFailure` to be raised after the scan completes.
    """

    filename = _validate_manifest_filename(manifest_filename)
    byte_limit = _validate_max_manifest_bytes(max_manifest_bytes)
    if not isinstance(strict, bool):
        raise TypeError("strict must be a bool")

    root_path = Path(root)
    discovered: list[DiscoveredPluginManifest] = []
    errors: list[PluginManifestDiscoveryError] = []
    seen_names: dict[str, DiscoveredPluginManifest] = {}

    root_resolved, root_error = _inspect_root(root_path)
    if root_error is not None:
        errors.append(root_error)
        return _finish_discovery(discovered, errors, strict=strict)
    if root_resolved is None:
        errors.append(
            _make_error(
                "root_unreadable",
                f"Unable to inspect plugin root {root_path}",
                path=root_path,
                error_type="OSError",
            )
        )
        return _finish_discovery(discovered, errors, strict=strict)

    try:
        with os.scandir(root_path) as iterator:
            entries = sorted(iterator, key=lambda entry: entry.name)
    except OSError as exc:
        errors.append(
            _make_error(
                "root_unreadable",
                f"Unable to read plugin root {root_path}: {exc}",
                path=root_path,
                error_type=type(exc).__name__,
            )
        )
        return _finish_discovery(discovered, errors, strict=strict)

    for entry in entries:
        directory_path = root_path / entry.name
        try:
            is_symlink = entry.is_symlink()
        except OSError as exc:
            errors.append(
                _make_error(
                    "directory_unreadable",
                    f"Unable to inspect plugin directory {directory_path}: {exc}",
                    path=directory_path,
                    error_type=type(exc).__name__,
                    directory=directory_path,
                )
            )
            continue
        if is_symlink:
            try:
                target_is_directory = entry.is_dir(follow_symlinks=True)
            except OSError:
                target_is_directory = False
            if target_is_directory:
                errors.append(
                    _make_error(
                        "symlink_directory",
                        f"Symbolic-link plugin directories are not allowed: {directory_path}",
                        path=directory_path,
                        error_type="SymlinkNotAllowedError",
                        directory=directory_path,
                    )
                )
            continue
        try:
            is_directory = entry.is_dir(follow_symlinks=False)
        except OSError as exc:
            errors.append(
                _make_error(
                    "directory_unreadable",
                    f"Unable to inspect plugin directory {directory_path}: {exc}",
                    path=directory_path,
                    error_type=type(exc).__name__,
                    directory=directory_path,
                )
            )
            continue
        if not is_directory:
            continue

        try:
            resolved_directory = directory_path.resolve(strict=True)
        except OSError as exc:
            errors.append(
                _make_error(
                    "directory_unreadable",
                    f"Unable to resolve plugin directory {directory_path}: {exc}",
                    path=directory_path,
                    error_type=type(exc).__name__,
                    directory=directory_path,
                )
            )
            continue
        if (
            resolved_directory == root_resolved
            or not _is_within_root(resolved_directory, root_resolved)
        ):
            errors.append(
                _make_error(
                    "path_outside_root",
                    f"Plugin directory escapes the configured root: {directory_path}",
                    path=directory_path,
                    error_type="PathContainmentError",
                    directory=directory_path,
                )
            )
            continue

        manifest_path = directory_path / filename
        try:
            manifest_stat = manifest_path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(
                _make_error(
                    "manifest_unreadable",
                    f"Unable to inspect plugin manifest {manifest_path}: {exc}",
                    path=manifest_path,
                    error_type=type(exc).__name__,
                    directory=directory_path,
                )
            )
            continue
        if stat.S_ISLNK(manifest_stat.st_mode):
            errors.append(
                _make_error(
                    "symlink_manifest",
                    f"Symbolic-link plugin manifests are not allowed: {manifest_path}",
                    path=manifest_path,
                    error_type="SymlinkNotAllowedError",
                    directory=directory_path,
                )
            )
            continue
        if not stat.S_ISREG(manifest_stat.st_mode):
            errors.append(
                _make_error(
                    "manifest_not_regular_file",
                    f"Plugin manifest must be a regular file: {manifest_path}",
                    path=manifest_path,
                    error_type="InvalidManifestFileError",
                    directory=directory_path,
                )
            )
            continue

        try:
            resolved_manifest = manifest_path.resolve(strict=True)
        except OSError as exc:
            errors.append(
                _make_error(
                    "manifest_unreadable",
                    f"Unable to resolve plugin manifest {manifest_path}: {exc}",
                    path=manifest_path,
                    error_type=type(exc).__name__,
                    directory=directory_path,
                )
            )
            continue
        if not _is_within_root(resolved_manifest, root_resolved):
            errors.append(
                _make_error(
                    "path_outside_root",
                    f"Plugin manifest escapes the configured root: {manifest_path}",
                    path=manifest_path,
                    error_type="PathContainmentError",
                    directory=directory_path,
                )
            )
            continue
        if manifest_stat.st_size > byte_limit:
            errors.append(
                _make_error(
                    "manifest_too_large",
                    "Plugin manifest exceeds the "
                    f"{byte_limit}-byte size limit: {manifest_path}",
                    path=manifest_path,
                    error_type="ManifestSizeError",
                    directory=directory_path,
                )
            )
            continue

        try:
            raw_data = _read_manifest_bytes(manifest_path, max_bytes=byte_limit)
        except _ManifestFileRejected as exc:
            errors.append(
                _make_error(
                    exc.code,
                    f"{exc.message}: {manifest_path}",
                    path=manifest_path,
                    error_type=exc.error_type,
                    directory=directory_path,
                )
            )
            continue
        except OSError as exc:
            if getattr(exc, "errno", None) == errno.ELOOP:
                errors.append(
                    _make_error(
                        "symlink_manifest",
                        f"Symbolic-link plugin manifests are not allowed: {manifest_path}",
                        path=manifest_path,
                        error_type="SymlinkNotAllowedError",
                        directory=directory_path,
                    )
                )
            else:
                errors.append(
                    _make_error(
                        "manifest_unreadable",
                        f"Unable to read plugin manifest {manifest_path}: {exc}",
                        path=manifest_path,
                        error_type=type(exc).__name__,
                        directory=directory_path,
                    )
                )
            continue

        try:
            text = raw_data.decode("utf-8")
        except UnicodeDecodeError as exc:
            errors.append(
                _make_error(
                    "invalid_utf8",
                    f"Plugin manifest is not valid UTF-8: {exc}",
                    path=manifest_path,
                    error_type=type(exc).__name__,
                    directory=directory_path,
                )
            )
            continue

        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, RecursionError) as exc:
            errors.append(
                _make_error(
                    "invalid_json",
                    f"Plugin manifest contains invalid JSON: {exc}",
                    path=manifest_path,
                    error_type=type(exc).__name__,
                    directory=directory_path,
                )
            )
            continue

        try:
            manifest = PluginManifest.from_dict(cast(Mapping[str, Any], payload))
        except PluginManifestError as exc:
            errors.append(
                _make_error(
                    "invalid_manifest",
                    f"Plugin manifest failed validation: {exc}",
                    path=manifest_path,
                    error_type=type(exc).__name__,
                    directory=directory_path,
                    field=exc.field,
                    reason=exc.reason,
                )
            )
            continue

        previous = seen_names.get(manifest.name)
        if previous is not None:
            errors.append(
                _make_error(
                    "duplicate_plugin_name",
                    f"Duplicate plugin name {manifest.name!r} at {manifest_path}; "
                    f"keeping earlier manifest {previous.source_path}",
                    path=manifest_path,
                    error_type="PluginConflictError",
                    directory=directory_path,
                    plugin_name=manifest.name,
                )
            )
            continue

        discovered_plugin = DiscoveredPluginManifest(
            manifest=manifest,
            source_path=manifest_path,
        )
        seen_names[manifest.name] = discovered_plugin
        discovered.append(discovered_plugin)

    return _finish_discovery(discovered, errors, strict=strict)


__all__ = [
    "DEFAULT_MANIFEST_FILENAME",
    "DEFAULT_MAX_MANIFEST_BYTES",
    "DiscoveredPluginManifest",
    "PluginDiscoveryFailure",
    "PluginManifestDiscoveryError",
    "PluginManifestDiscoveryResult",
    "discover_plugin_manifests",
]

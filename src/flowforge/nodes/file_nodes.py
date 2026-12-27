"""Sandboxed filesystem action nodes confined to a host-provided root."""

from __future__ import annotations

import base64
import binascii
import fnmatch
import hashlib
import os
import stat
import tempfile
from pathlib import Path, PureWindowsPath
from typing import Any

from ..engine.context import ExecutionContext
from .errors import NodeConfigError, NodeExecutionError
from .paths import coerce_bool

DEFAULT_FILE_READ_BYTES = 1024 * 1024
MAX_FILE_READ_BYTES = 10 * 1024 * 1024
MAX_FILE_WRITE_BYTES = 10 * 1024 * 1024
DEFAULT_FILE_LIST_ENTRIES = 1000
MAX_FILE_LIST_ENTRIES = 10000


class _FileSandbox:
    """Resolve relative node paths strictly inside one injected root."""

    def __init__(self, file_root: str | os.PathLike[str] | None) -> None:
        if file_root is None:
            self._root: Path | None = None
            return
        if isinstance(file_root, bool):
            raise NodeConfigError(
                "file_root must be a filesystem path",
                details={"field": "file_root", "value": repr(file_root)},
            )
        try:
            raw_root = os.fspath(file_root)
        except TypeError:
            raise NodeConfigError(
                "file_root must be a filesystem path",
                details={"field": "file_root", "value_type": type(file_root).__name__},
            ) from None
        if not isinstance(raw_root, str) or not raw_root:
            raise NodeConfigError(
                "file_root must be a non-empty filesystem path",
                details={"field": "file_root", "value": repr(file_root)},
            )
        try:
            root = Path(raw_root).resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise NodeConfigError(
                "file_root could not be resolved",
                details={
                    "field": "file_root",
                    "reason": "path_resolution_failed",
                    "strerror": getattr(exc, "strerror", str(exc)),
                },
            ) from None
        if not root.is_dir():
            raise NodeConfigError(
                "file_root must reference an existing directory",
                details={"field": "file_root", "reason": "not_a_directory"},
            )
        self._root = root

    def require_root(self) -> Path:
        if self._root is None:
            raise NodeConfigError(
                "File nodes require a configured file_root; pass "
                "file_root=... to register_builtin_nodes",
                details={"field": "file_root", "reason": "missing_file_root"},
            )
        if not self._root.is_dir():
            raise NodeConfigError(
                "Configured file_root no longer references a directory",
                details={"field": "file_root", "reason": "not_a_directory"},
            )
        return self._root

    def resolve(
        self,
        raw_path: object,
        *,
        allow_root: bool = False,
    ) -> tuple[Path, str]:
        root = self.require_root()
        if raw_path is None:
            if allow_root:
                return root, "."
            raise NodeConfigError(
                "File node requires a non-empty 'path'",
                details={"field": "path", "value": repr(raw_path)},
            )
        if not isinstance(raw_path, str):
            raise NodeConfigError(
                "File node path must be a string",
                details={"field": "path", "value_type": type(raw_path).__name__},
            )
        if "\x00" in raw_path:
            raise NodeConfigError(
                "File node path must not contain NUL bytes",
                details={"field": "path", "reason": "invalid_path"},
            )
        if raw_path == "":
            if allow_root:
                return root, "."
            raise NodeConfigError(
                "File node requires a non-empty 'path'",
                details={"field": "path", "value": repr(raw_path)},
            )

        relative = Path(raw_path)
        windows_path = PureWindowsPath(raw_path)
        if (
            relative.is_absolute()
            or windows_path.is_absolute()
            or windows_path.drive
            or windows_path.root
        ):
            raise NodeConfigError(
                "File node path must be relative to file_root",
                details={
                    "field": "path",
                    "path": raw_path,
                    "reason": "absolute_path",
                },
            )
        if ".." in relative.parts or ".." in windows_path.parts:
            raise NodeConfigError(
                "File node path must not contain '..' traversal segments",
                details={
                    "field": "path",
                    "path": raw_path,
                    "reason": "path_traversal",
                },
            )

        try:
            candidate = (root / relative).resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise NodeConfigError(
                "File node path could not be resolved safely",
                details={
                    "field": "path",
                    "path": raw_path,
                    "reason": "path_resolution_failed",
                    "strerror": getattr(exc, "strerror", str(exc)),
                },
            ) from None
        if not candidate.is_relative_to(root):
            raise NodeConfigError(
                "File node path escapes configured file_root",
                details={
                    "field": "path",
                    "path": raw_path,
                    "reason": "symlink_escape",
                },
            )
        return candidate, candidate.relative_to(root).as_posix() or "."


class FileReadNode:
    """Read a bounded file from the configured sandbox root."""

    def __init__(self, file_root: str | os.PathLike[str] | None = None) -> None:
        self._sandbox = _FileSandbox(file_root)

    def __call__(self, context: ExecutionContext) -> dict[str, Any]:
        config = context.config
        self._sandbox.require_root()
        target, relative = self._sandbox.resolve(config.get("path"))
        encoding = _normalize_encoding(config.get("encoding", "utf-8"))
        max_bytes = _bounded_integer(
            config.get("max_bytes", DEFAULT_FILE_READ_BYTES),
            field="max_bytes",
            maximum=MAX_FILE_READ_BYTES,
        )
        try:
            file_stat = target.stat()
        except OSError as exc:
            raise _os_failure(exc, path=relative, operation="read") from None
        if not stat.S_ISREG(file_stat.st_mode):
            raise NodeExecutionError(
                "File read target is not a regular file",
                details={"path": relative, "reason": "not_a_file"},
            )
        if file_stat.st_size > max_bytes:
            raise _file_too_large(relative, file_stat.st_size, max_bytes)
        try:
            with target.open("rb") as handle:
                data = handle.read(max_bytes + 1)
        except OSError as exc:
            raise _os_failure(exc, path=relative, operation="read") from None
        if len(data) > max_bytes:
            raise _file_too_large(relative, len(data), max_bytes)

        if encoding == "base64":
            content = base64.b64encode(data).decode("ascii")
        else:
            try:
                content = data.decode("utf-8")
            except UnicodeDecodeError:
                raise NodeExecutionError(
                    "File read content is not valid utf-8",
                    details={
                        "path": relative,
                        "reason": "decode_error",
                        "encoding": "utf-8",
                    },
                ) from None
        return {
            "content": content,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "path": relative,
        }


class FileWriteNode:
    """Atomically write a bounded file inside the configured sandbox root."""

    def __init__(self, file_root: str | os.PathLike[str] | None = None) -> None:
        self._sandbox = _FileSandbox(file_root)

    def __call__(self, context: ExecutionContext) -> dict[str, Any]:
        config = context.config
        root = self._sandbox.require_root()
        target, relative = self._sandbox.resolve(config.get("path"))
        content = config.get("content")
        if not isinstance(content, str):
            raise NodeConfigError(
                "file_write requires 'content' as a string or template",
                details={
                    "kind": "file_write",
                    "field": "content",
                    "value_type": type(content).__name__,
                },
            )
        encoding = _normalize_encoding(config.get("encoding", "utf-8"))
        overwrite = coerce_bool(
            config.get("overwrite"),
            field="overwrite",
            default=False,
        )
        create_parents = coerce_bool(
            config.get("create_parents"),
            field="create_parents",
            default=False,
        )
        if encoding == "base64":
            try:
                data = base64.b64decode(content.encode("ascii"), validate=True)
            except (binascii.Error, UnicodeEncodeError, ValueError):
                raise NodeConfigError(
                    "file_write base64 content is invalid",
                    details={
                        "kind": "file_write",
                        "field": "content",
                        "reason": "invalid_base64",
                    },
                ) from None
        else:
            try:
                data = content.encode("utf-8")
            except UnicodeEncodeError:
                raise NodeConfigError(
                    "file_write content cannot be encoded as utf-8",
                    details={
                        "kind": "file_write",
                        "field": "content",
                        "reason": "invalid_utf8",
                    },
                ) from None
        if len(data) > MAX_FILE_WRITE_BYTES:
            raise NodeExecutionError(
                "File write exceeds the 10 MiB limit",
                details={
                    "path": relative,
                    "size": len(data),
                    "max_bytes": MAX_FILE_WRITE_BYTES,
                    "reason": "file_too_large",
                },
            )

        if target.exists() and target.is_dir():
            raise NodeExecutionError(
                "File write target is a directory",
                details={"path": relative, "reason": "is_directory"},
            )
        parent = target.parent
        if not parent.exists():
            if not create_parents:
                raise NodeExecutionError(
                    "File write parent directory does not exist",
                    details={"path": relative, "reason": "parent_not_found"},
                )
            try:
                parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise _os_failure(exc, path=relative, operation="write") from None
            try:
                resolved_parent = parent.resolve(strict=False)
            except (OSError, RuntimeError) as exc:
                raise NodeConfigError(
                    "File write parent could not be resolved safely",
                    details={
                        "field": "path",
                        "path": config.get("path"),
                        "reason": "path_resolution_failed",
                        "strerror": getattr(exc, "strerror", str(exc)),
                    },
                ) from None
            if not resolved_parent.is_relative_to(root):
                raise NodeConfigError(
                    "File write parent escapes configured file_root",
                    details={
                        "field": "path",
                        "path": config.get("path"),
                        "reason": "symlink_escape",
                    },
                )
        elif not parent.is_dir():
            raise NodeExecutionError(
                "File write parent is not a directory",
                details={"path": relative, "reason": "parent_not_a_directory"},
            )

        existed = target.exists()
        if existed and not overwrite:
            raise _file_exists(relative)
        created = not existed
        overwritten = existed

        temp_path: Path | None = None
        descriptor: int | None = None
        try:
            descriptor, temp_name = tempfile.mkstemp(
                prefix=".flowforge-",
                suffix=".tmp",
                dir=str(parent),
            )
            temp_path = Path(temp_name)
            handle = os.fdopen(descriptor, "wb")
            descriptor = None
            with handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if not overwrite and target.exists():
                raise _file_exists(relative)
            os.replace(temp_path, target)
        except NodeExecutionError:
            raise
        except OSError as exc:
            raise _os_failure(exc, path=relative, operation="write") from None
        finally:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        return {
            "path": relative,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "created": created,
            "overwritten": overwritten,
        }


class FileListNode:
    """List bounded entries beneath the configured sandbox root."""

    def __init__(self, file_root: str | os.PathLike[str] | None = None) -> None:
        self._sandbox = _FileSandbox(file_root)

    def __call__(self, context: ExecutionContext) -> dict[str, Any]:
        config = context.config
        root = self._sandbox.require_root()
        target, relative = self._sandbox.resolve(
            config.get("path"),
            allow_root=True,
        )
        pattern = config.get("pattern", "*")
        if not isinstance(pattern, str) or not pattern:
            raise NodeConfigError(
                "file_list pattern must be a non-empty string",
                details={"field": "pattern", "value": repr(pattern)},
            )
        recursive = coerce_bool(
            config.get("recursive"),
            field="recursive",
            default=False,
        )
        max_entries = _bounded_integer(
            config.get("max_entries", DEFAULT_FILE_LIST_ENTRIES),
            field="max_entries",
            maximum=MAX_FILE_LIST_ENTRIES,
        )
        try:
            target_stat = target.stat()
        except OSError as exc:
            raise _os_failure(exc, path=relative, operation="list") from None
        if not stat.S_ISDIR(target_stat.st_mode):
            raise NodeExecutionError(
                "File list target is not a directory",
                details={"path": relative, "reason": "not_a_directory"},
            )

        entries: list[dict[str, Any]] = []
        truncated = False

        def walk(current: Path, current_relative: Path) -> bool:
            nonlocal truncated
            current_label = current_relative.as_posix() or "."
            try:
                with os.scandir(current) as iterator:
                    children = sorted(iterator, key=lambda item: item.name)
            except OSError as exc:
                raise _os_failure(exc, path=current_label, operation="list") from None
            for child in children:
                try:
                    if child.is_symlink():
                        continue
                    child_path = Path(child.path)
                    resolved_child = child_path.resolve(strict=False)
                    if not resolved_child.is_relative_to(root):
                        continue
                    is_dir = child.is_dir(follow_symlinks=False)
                    is_file = child.is_file(follow_symlinks=False)
                    if not is_dir and not is_file:
                        continue
                    child_relative = current_relative / child.name
                    relative_text = child_relative.as_posix()
                    if _matches_pattern(relative_text, child.name, pattern):
                        if len(entries) >= max_entries:
                            truncated = True
                            return False
                        size = 0
                        if is_file:
                            size = child.stat(follow_symlinks=False).st_size
                        entries.append(
                            {
                                "path": relative_text,
                                "is_dir": is_dir,
                                "size": size,
                            }
                        )
                    if recursive and is_dir:
                        if not walk(resolved_child, child_relative):
                            return False
                except OSError as exc:
                    raise _os_failure(
                        exc,
                        path=(current_relative / child.name).as_posix(),
                        operation="list",
                    ) from None
            return True

        initial_relative = target.relative_to(root)
        walk(target, initial_relative)
        return {
            "entries": entries,
            "count": len(entries),
            "truncated": truncated,
        }


def file_read(
    context: ExecutionContext,
    *,
    file_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Run one file read handler with an optional injected sandbox root."""

    return FileReadNode(file_root)(context)


def file_write(
    context: ExecutionContext,
    *,
    file_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Run one file write handler with an optional injected sandbox root."""

    return FileWriteNode(file_root)(context)


def file_list(
    context: ExecutionContext,
    *,
    file_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Run one file list handler with an optional injected sandbox root."""

    return FileListNode(file_root)(context)


def register_handlers(
    registry: Any,
    *,
    file_root: str | os.PathLike[str] | None = None,
) -> None:
    """Register the sandboxed file action kinds on a HandlerRegistry."""

    registry.register_kind("action", "file_read", FileReadNode(file_root))
    registry.register_kind("action", "file_write", FileWriteNode(file_root))
    registry.register_kind("action", "file_list", FileListNode(file_root))


def _normalize_encoding(value: object) -> str:
    if not isinstance(value, str):
        raise NodeConfigError(
            "File encoding must be 'utf-8' or 'base64'",
            details={"field": "encoding", "value": repr(value)},
        )
    normalized = value.strip().lower().replace("_", "-")
    if normalized in {"utf-8", "utf8"}:
        return "utf-8"
    if normalized == "base64":
        return "base64"
    raise NodeConfigError(
        "File encoding must be 'utf-8' or 'base64'",
        details={
            "field": "encoding",
            "value": repr(value),
            "allowed": ["utf-8", "base64"],
        },
    )


def _bounded_integer(value: object, *, field: str, maximum: int) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 1
        or value > maximum
    ):
        raise NodeConfigError(
            f"{field} must be an integer between 1 and {maximum}",
            details={
                "field": field,
                "value": repr(value),
                "minimum": 1,
                "maximum": maximum,
            },
        )
    return value


def _matches_pattern(relative_path: str, name: str, pattern: str) -> bool:
    return fnmatch.fnmatchcase(relative_path, pattern) or fnmatch.fnmatchcase(
        name,
        pattern,
    )


def _file_too_large(path: str, size: int, max_bytes: int) -> NodeExecutionError:
    return NodeExecutionError(
        f"File size {size} exceeds max_bytes limit {max_bytes}",
        details={
            "path": path,
            "size": size,
            "max_bytes": max_bytes,
            "reason": "file_too_large",
        },
    )


def _file_exists(path: str) -> NodeExecutionError:
    return NodeExecutionError(
        "File already exists and overwrite is disabled",
        details={"path": path, "reason": "file_exists"},
    )


def _os_failure(exc: OSError, *, path: str, operation: str) -> NodeExecutionError:
    if isinstance(exc, FileNotFoundError):
        reason = "not_found"
    elif isinstance(exc, PermissionError):
        reason = "permission_denied"
    elif isinstance(exc, IsADirectoryError):
        reason = "is_directory"
    elif isinstance(exc, NotADirectoryError):
        reason = "not_a_directory"
    elif isinstance(exc, FileExistsError):
        reason = "file_exists"
    else:
        reason = "os_error"
    return NodeExecutionError(
        f"Unable to {operation} file",
        details={
            "path": path,
            "reason": reason,
            "operation": operation,
            "errno": exc.errno,
            "strerror": exc.strerror,
        },
    )

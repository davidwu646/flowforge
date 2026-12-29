"""Safe generation of starter projects for FlowForge plugins."""

from __future__ import annotations

import json
import keyword
import os
import stat
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .errors import PluginError
from .manifest import PluginManifest

_SDK_API_VERSION = "1.0"
_MIN_FLOWFORGE_VERSION = "0.6.0"
_DEFAULT_VERSION = "0.1.0"
_DEFAULT_DESCRIPTION = "A FlowForge plugin."
_DEFAULT_AUTHOR = "FlowForge"
_MANIFEST_FILENAME = "flowforge-plugin.json"
_README_FILENAME = "README.md"
_DEFAULT_FILE_MODE = 0o644


class PluginScaffoldError(PluginError, ValueError):
    """Raised when a plugin scaffold cannot be created safely."""

    code = "PLUGIN_SCAFFOLD_ERROR"


@dataclass(frozen=True, slots=True)
class PluginScaffoldResult:
    """Structured result returned after generating a plugin scaffold.

    Attributes:
        target_dir: Canonical path of the directory containing the scaffold.
        files: Generated file paths relative to ``target_dir`` in POSIX form.
        manifest: Validated manifest matching the generated JSON file.
    """

    target_dir: Path
    files: tuple[str, ...]
    manifest: PluginManifest

    @property
    def generated_files(self) -> tuple[str, ...]:
        """Return the generated file paths relative to ``target_dir``."""

        return self.files


@dataclass(frozen=True, slots=True)
class _ScaffoldFile:
    """Internal representation of one generated file."""

    relative_path: Path
    content: str


def create_plugin_scaffold(
    target_dir: str | os.PathLike[str],
    name: str,
    version: str = _DEFAULT_VERSION,
    description: str = _DEFAULT_DESCRIPTION,
    author: str = _DEFAULT_AUTHOR,
    capabilities: Iterable[str] = (),
    overwrite: bool = False,
) -> PluginScaffoldResult:
    """Generate a runnable FlowForge plugin project in ``target_dir``.

    The generated project contains a manifest compatible with
    :meth:`PluginManifest.from_dict`, an importable plugin package exposing
    ``get_plugin_manifest`` and ``get_node_specs``, a README, and a unittest
    suite for the generated package's ``<name>.echo`` node.

    Plugin metadata is validated through :class:`PluginManifest` before any
    filesystem changes are made. Existing non-empty target directories are
    rejected unless ``overwrite`` is ``True``; even then, only files owned by
    this scaffold are replaced, and unrelated files are preserved. Symbolic
    links, non-regular generated file destinations, and paths that would leave
    the target directory are rejected.

    Args:
        target_dir: Directory that will contain the generated project.
        name: Manifest-compliant plugin name.
        version: Semantic version written to the manifest.
        description: Human-readable plugin description.
        author: Plugin author or maintainer.
        capabilities: Iterable of known FlowForge capability names.
        overwrite: Whether existing scaffold-owned files may be replaced.

    Returns:
        A :class:`PluginScaffoldResult` with relative paths and the manifest.

    Raises:
        PluginManifestError: If plugin metadata fails manifest validation.
        PluginScaffoldError: If the target is unsafe, non-empty without
            ``overwrite``, conflicts with generated paths, or cannot be
            written atomically.
    """

    manifest = PluginManifest(
        name=name,
        version=version,
        api_version=_SDK_API_VERSION,
        description=description,
        author=author,
        entry_point=f"{_package_name(name)}:get_plugin_manifest",
        capabilities=capabilities,
        min_flowforge_version=_MIN_FLOWFORGE_VERSION,
    )
    package_name = _package_name(manifest.name)
    files = _build_files(manifest, package_name)

    target_path = _normalize_target_dir(target_dir)
    _validate_target(target_path, overwrite=overwrite)
    _validate_generated_paths(target_path, files)

    manifest_path = target_path / _MANIFEST_FILENAME
    target_was_missing = not target_path.exists()
    created_dirs: list[Path] = []
    staged: list[tuple[Path, Path]] = []
    committed: list[tuple[Path, bytes | None, int | None]] = []
    backups: dict[Path, tuple[bytes, int] | None] = {}

    try:
        if target_was_missing:
            for missing_dir in reversed(_missing_directories(target_path)):
                missing_dir.mkdir(exist_ok=False)
                created_dirs.append(missing_dir)
        elif target_path.is_symlink() or not target_path.is_dir():
            raise PluginScaffoldError(
                f"Plugin scaffold target is not a safe directory: {target_path}",
                details={"target_dir": str(target_path), "reason": "unsafe_target"},
            )

        resolved_target = target_path.resolve(strict=True)
        for scaffold_file in files:
            destination = resolved_target / scaffold_file.relative_path
            parent = destination.parent
            if not parent.exists():
                parent.mkdir(parents=True, exist_ok=False)
                created_dirs.append(parent)
            backups[destination] = _capture_existing_file(destination)

        for scaffold_file in files:
            destination = resolved_target / scaffold_file.relative_path
            existing = backups[destination]
            mode = existing[1] if existing is not None else _DEFAULT_FILE_MODE
            temp_path = _stage_bytes(
                destination,
                scaffold_file.content.encode("utf-8"),
                mode,
            )
            staged.append((temp_path, destination))

        for temp_path, destination in staged:
            os.replace(temp_path, destination)
            existing = backups[destination]
            if existing is None:
                committed.append((destination, None, None))
            else:
                committed.append((destination, existing[0], existing[1]))
    except OSError as exc:
        rollback_errors = _rollback(staged, committed, created_dirs)
        details: dict[str, object] = {
            "target_dir": str(target_path),
            "reason": "write_failed",
        }
        if rollback_errors:
            details["rollback_errors"] = [str(error) for error in rollback_errors]
        raise PluginScaffoldError(
            f"Failed to write plugin scaffold to {target_path}: {exc}",
            details=details,
        ) from exc
    except BaseException:
        _rollback(staged, committed, created_dirs)
        raise

    resolved_target = target_path.resolve(strict=True)
    return PluginScaffoldResult(
        target_dir=resolved_target,
        files=tuple(scaffold_file.relative_path.as_posix() for scaffold_file in files),
        manifest=manifest,
    )


def _package_name(plugin_name: str) -> str:
    """Return the importable Python package name for a manifest name."""

    candidate = plugin_name.replace("-", "_")
    if not candidate.isidentifier() or keyword.iskeyword(candidate):
        return f"plugin_{candidate}"
    return candidate


def _build_files(manifest: PluginManifest, package_name: str) -> tuple[_ScaffoldFile, ...]:
    """Build the complete set of scaffold files before touching disk."""

    return (
        _ScaffoldFile(
            relative_path=Path(_MANIFEST_FILENAME),
            content=_render_manifest(manifest),
        ),
        _ScaffoldFile(
            relative_path=Path(_README_FILENAME),
            content=_render_readme(manifest, package_name),
        ),
        _ScaffoldFile(
            relative_path=Path(package_name) / "__init__.py",
            content=_render_package_init(manifest),
        ),
        _ScaffoldFile(
            relative_path=Path("tests") / f"test_{package_name}_plugin.py",
            content=_render_plugin_test(manifest, package_name),
        ),
    )


def _render_manifest(manifest: PluginManifest) -> str:
    """Render the JSON manifest consumed by ``PluginManifest.from_dict``."""

    return json.dumps(manifest.to_dict(), indent=2, ensure_ascii=False) + "\n"


def _render_readme(manifest: PluginManifest, package_name: str) -> str:
    """Render project documentation with installation, config, and dev notes."""

    description = manifest.description or "A FlowForge plugin."
    author = manifest.author or "Not specified"
    capabilities = ", ".join(sorted(manifest.capabilities)) or "none"
    test_filename = f"test_{package_name}_plugin.py"
    return f"""# {manifest.name}

{description}

- Version: `{manifest.version}`
- Author: `{author}`
- SDK API version: `{manifest.api_version}`
- Capabilities: `{capabilities}`

## Installation

This directory is a self-contained FlowForge plugin project. Keep
`{_MANIFEST_FILENAME}` next to the `{package_name}/` package and make the
project root importable when loading the plugin.

```python
import json
import sys
from pathlib import Path

from flowforge.plugins import PluginManifest

project_root = Path("path/to/{manifest.name}")
sys.path.insert(0, str(project_root))
manifest = PluginManifest.from_dict(
    json.loads((project_root / "{_MANIFEST_FILENAME}").read_text(encoding="utf-8"))
)
```

## Configuration

The scaffold requires no configuration values. Adjust `{_MANIFEST_FILENAME}`
to change metadata or declare FlowForge capabilities.

The generated plugin exposes the `{manifest.name}.echo` node. Its handler
returns a copy of the input mapping with an added `"plugin"` field containing
`{manifest.name!r}`.

## Development

Run the generated unittest suite from the project root:

```bash
python -m unittest discover -s tests -p "{test_filename}" -v
```

Import the package directly during development:

```python
import {package_name}

manifest = {package_name}.get_plugin_manifest()
node_specs = {package_name}.get_node_specs()
```
"""


def _render_package_init(manifest: PluginManifest) -> str:
    """Render an importable plugin package exposing manifest and node specs."""

    capabilities = ", ".join(repr(item) for item in sorted(manifest.capabilities))
    capabilities_expr = f"frozenset({{{capabilities}}})" if capabilities else "frozenset()"
    return f'''"""FlowForge plugin package for {manifest.name}."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from flowforge.plugins import PluginManifest, PluginNodeSpec

PLUGIN_NAME = {manifest.name!r}


def get_plugin_manifest() -> PluginManifest:
    """Return the validated manifest for this plugin."""

    return PluginManifest(
        name=PLUGIN_NAME,
        version={manifest.version!r},
        api_version={manifest.api_version!r},
        description={manifest.description!r},
        author={manifest.author!r},
        entry_point={manifest.entry_point!r},
        capabilities={capabilities_expr},
        min_flowforge_version={manifest.min_flowforge_version!r},
    )


def echo_handler(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of the node inputs annotated with the plugin name."""

    result = dict(inputs)
    result["plugin"] = PLUGIN_NAME
    return result


def get_node_specs() -> tuple[PluginNodeSpec, ...]:
    """Return the node specifications exposed by this plugin."""

    return (
        PluginNodeSpec(
            node_type=f"{{PLUGIN_NAME}}.echo",
            display_name="Echo",
            description="Echo the input mapping and annotate it with the plugin name.",
            parameters_schema={{
                "type": "object",
                "properties": {{}},
            }},
            handler=echo_handler,
        ),
    )


__all__ = ["PLUGIN_NAME", "echo_handler", "get_node_specs", "get_plugin_manifest"]
'''


def _render_plugin_test(manifest: PluginManifest, package_name: str) -> str:
    """Render a unittest module verifying the generated manifest and handler."""

    plugin_name_literal = repr(manifest.name)
    package_name_literal = repr(package_name)
    entry_point_literal = repr(manifest.entry_point)
    node_type_literal = repr(f"{manifest.name}.echo")
    return f'''"""Self-tests for the scaffolded {manifest.name} plugin."""

from __future__ import annotations

import importlib
import json
import sys
import unittest
from pathlib import Path

from flowforge.plugins import PluginManifest, PluginNodeSpec

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

PLUGIN_MODULE = importlib.import_module({package_name_literal})
MANIFEST_PATH = PROJECT_ROOT / "{_MANIFEST_FILENAME}"


class ScaffoldedPluginTests(unittest.TestCase):
    """Verify the generated manifest and echo node."""

    def test_manifest_file_is_valid(self) -> None:
        """The generated JSON manifest can be parsed by PluginManifest.from_dict."""

        payload = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        manifest = PluginManifest.from_dict(payload)
        self.assertEqual(manifest.name, {plugin_name_literal})
        self.assertEqual(manifest.entry_point, {entry_point_literal})

    def test_exposed_manifest_matches_manifest_file(self) -> None:
        """The package exports the same manifest as the JSON file."""

        payload = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        expected = PluginManifest.from_dict(payload)
        self.assertEqual(PLUGIN_MODULE.get_plugin_manifest(), expected)

    def test_node_specs_expose_echo_node(self) -> None:
        """get_node_specs returns a PluginNodeSpec for the echo node."""

        specs = PLUGIN_MODULE.get_node_specs()
        self.assertTrue(specs)
        echo_spec = next(
            spec for spec in specs if spec.node_type == {node_type_literal}
        )
        self.assertIsInstance(echo_spec, PluginNodeSpec)
        self.assertTrue(callable(echo_spec.handler))

    def test_echo_handler_echoes_input_and_plugin_name(self) -> None:
        """The echo handler preserves inputs and adds the plugin name."""

        specs = PLUGIN_MODULE.get_node_specs()
        echo_spec = next(
            spec for spec in specs if spec.node_type == {node_type_literal}
        )
        payload = {{"message": "hello", "count": 2}}
        result = echo_spec.handler(payload)
        self.assertEqual(
            result,
            {{"message": "hello", "count": 2, "plugin": {plugin_name_literal}}},
        )
        self.assertEqual(payload, {{"message": "hello", "count": 2}})


if __name__ == "__main__":
    unittest.main()
'''


def _normalize_target_dir(target_dir: str | os.PathLike[str]) -> Path:
    """Convert a path-like target into a non-empty ``Path``."""

    try:
        raw_path = os.fspath(target_dir)
    except TypeError as exc:
        raise PluginScaffoldError(
            "Plugin scaffold target_dir must be a path-like object",
            details={"value_type": type(target_dir).__name__, "reason": "invalid_target"},
        ) from exc
    if not isinstance(raw_path, str):
        raise PluginScaffoldError(
            "Plugin scaffold target_dir must resolve to a string path",
            details={"value_type": type(raw_path).__name__, "reason": "invalid_target"},
        )
    if not raw_path:
        raise PluginScaffoldError(
            "Plugin scaffold target_dir must not be empty",
            details={"reason": "invalid_target"},
        )
    return Path(raw_path)


def _validate_target(target_path: Path, *, overwrite: bool) -> None:
    """Validate target existence, type, emptiness, and symlink safety."""

    if target_path.is_symlink():
        raise PluginScaffoldError(
            f"Plugin scaffold target must not be a symbolic link: {target_path}",
            details={"target_dir": str(target_path), "reason": "symlink_target"},
        )
    if target_path.exists():
        if not target_path.is_dir():
            raise PluginScaffoldError(
                f"Plugin scaffold target exists and is not a directory: {target_path}",
                details={"target_dir": str(target_path), "reason": "not_directory"},
            )
        try:
            non_empty = next(target_path.iterdir(), None) is not None
        except OSError as exc:
            raise PluginScaffoldError(
                f"Cannot inspect plugin scaffold target directory: {target_path}",
                details={"target_dir": str(target_path), "reason": "target_unreadable"},
            ) from exc
        if non_empty and not overwrite:
            raise PluginScaffoldError(
                f"Plugin scaffold target directory is not empty: {target_path}",
                details={"target_dir": str(target_path), "reason": "target_not_empty"},
            )


def _validate_generated_paths(
    target_path: Path,
    files: tuple[_ScaffoldFile, ...],
) -> None:
    """Ensure every generated path is relative, unique, and contained safely."""

    resolved_root = target_path.resolve(strict=False)
    seen: set[Path] = set()
    for scaffold_file in files:
        relative_path = scaffold_file.relative_path
        if (
            relative_path.is_absolute()
            or not relative_path.parts
            or any(part in ("", ".", "..") for part in relative_path.parts)
        ):
            raise PluginScaffoldError(
                f"Generated scaffold path is not safely relative: {relative_path}",
                details={"target_dir": str(target_path), "reason": "unsafe_path"},
            )
        if relative_path in seen:
            raise PluginScaffoldError(
                f"Duplicate generated scaffold path: {relative_path}",
                details={"target_dir": str(target_path), "reason": "duplicate_path"},
            )
        seen.add(relative_path)
        _validate_path_components(target_path, relative_path)
        destination = target_path / relative_path
        try:
            destination.resolve(strict=False).relative_to(resolved_root)
        except ValueError as exc:
            raise PluginScaffoldError(
                f"Generated scaffold path escapes the target directory: {relative_path}",
                details={"target_dir": str(target_path), "reason": "path_escape"},
            ) from exc


def _validate_path_components(target_path: Path, relative_path: Path) -> None:
    """Reject symlinks and type conflicts along a generated path."""

    current = target_path
    for part in relative_path.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise PluginScaffoldError(
                f"Generated scaffold path traverses a symbolic link: {current}",
                details={"path": str(current), "reason": "symlink_component"},
            )
        if current.exists() and not current.is_dir():
            raise PluginScaffoldError(
                f"Generated scaffold parent path is not a directory: {current}",
                details={"path": str(current), "reason": "path_conflict"},
            )

    destination = target_path / relative_path
    if destination.is_symlink():
        raise PluginScaffoldError(
            f"Refusing to overwrite symbolic link at generated path: {destination}",
            details={"path": str(destination), "reason": "symlink_destination"},
        )
    if destination.exists() and not destination.is_file():
        raise PluginScaffoldError(
            f"Generated scaffold destination is not a regular file: {destination}",
            details={"path": str(destination), "reason": "path_conflict"},
        )


def _missing_directories(path: Path) -> list[Path]:
    """Return missing directories from ``path`` upward, deepest first."""

    missing: list[Path] = []
    current = path
    while not current.exists() and not current.is_symlink():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    return missing


def _capture_existing_file(destination: Path) -> tuple[bytes, int] | None:
    """Capture existing file contents and mode for transactional rollback."""

    if not destination.exists():
        return None
    try:
        metadata = destination.stat()
        return destination.read_bytes(), stat.S_IMODE(metadata.st_mode)
    except OSError as exc:
        raise PluginScaffoldError(
            f"Failed to read existing scaffold file for backup: {destination}",
            details={"path": str(destination), "reason": "backup_failed"},
        ) from exc


def _stage_bytes(destination: Path, content: bytes, mode: int) -> Path:
    """Write content to a temporary file next to ``destination``."""

    descriptor, temp_name = tempfile.mkstemp(
        dir=destination.parent,
        prefix=f".{destination.name}.",
        suffix=".tmp",
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, mode)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temp_path.unlink(missing_ok=True)
        raise
    return temp_path


def _rollback(
    staged: list[tuple[Path, Path]],
    committed: list[tuple[Path, bytes | None, int | None]],
    created_dirs: list[Path],
) -> list[OSError]:
    """Remove temporary files, restore committed files, and prune new dirs."""

    errors: list[OSError] = []
    for destination, original, mode in reversed(committed):
        if original is None:
            try:
                destination.unlink(missing_ok=True)
            except OSError as exc:
                errors.append(exc)
            continue
        restore_temp: Path | None = None
        try:
            restore_temp = _stage_bytes(
                destination,
                original,
                mode if mode is not None else _DEFAULT_FILE_MODE,
            )
            os.replace(restore_temp, destination)
            restore_temp = None
        except OSError as exc:
            errors.append(exc)
            if restore_temp is not None:
                try:
                    restore_temp.unlink(missing_ok=True)
                except OSError as cleanup_exc:
                    errors.append(cleanup_exc)
            try:
                destination.write_bytes(original)
                if mode is not None:
                    os.chmod(destination, mode)
            except OSError as fallback_exc:
                errors.append(fallback_exc)

    for temp_path, _ in staged:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError as exc:
            errors.append(exc)

    for directory in sorted(set(created_dirs), key=lambda item: len(item.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError as exc:
            errors.append(exc)
    return errors


__all__ = [
    "PluginScaffoldError",
    "PluginScaffoldResult",
    "create_plugin_scaffold",
]

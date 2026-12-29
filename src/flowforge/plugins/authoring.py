"""Authoring helpers for linting and scaffolding FlowForge plugin manifests."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .manifest import (
    ENTRY_POINT_PATTERN,
    KNOWN_CAPABILITIES,
    PLUGIN_NAME_PATTERN,
    SEMVER_PATTERN,
)

MIN_DESCRIPTION_LENGTH = 3
MAX_DESCRIPTION_LENGTH = 280

_REQUIRED_FIELDS = ("name", "version", "description")


@dataclass(frozen=True, slots=True)
class LintReport:
    """Structured result of linting a plugin manifest.

    Attributes:
        errors: Blocking validation issues that make the manifest invalid.
        warnings: Non-blocking issues that deserve attention but do not prevent
            the manifest from being accepted.
    """

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Return ``True`` when the manifest has no blocking errors."""
        return not self.errors


def _known_permissions_text() -> str:
    return ", ".join(sorted(KNOWN_CAPABILITIES))


def _lint_name(value: object, errors: list[str]) -> None:
    if not isinstance(value, str):
        errors.append("name must be a lowercase hyphenated string")
        return
    if PLUGIN_NAME_PATTERN.fullmatch(value) is None:
        errors.append(
            "name must be lowercase and hyphenated, matching "
            f"{PLUGIN_NAME_PATTERN.pattern!r}"
        )


def _lint_version(value: object, errors: list[str]) -> None:
    if not isinstance(value, str):
        errors.append("version must be a semantic version string")
        return
    if SEMVER_PATTERN.fullmatch(value) is None:
        errors.append(
            "version must be valid SemVer (MAJOR.MINOR.PATCH with optional "
            "prerelease and build metadata)"
        )


def _lint_description(value: object, errors: list[str]) -> None:
    if not isinstance(value, str):
        errors.append("description must be a string")
        return
    normalized = value.strip()
    if not normalized:
        errors.append("description must not be empty")
    elif len(normalized) < MIN_DESCRIPTION_LENGTH:
        errors.append(
            f"description must be at least {MIN_DESCRIPTION_LENGTH} characters long"
        )
    elif len(normalized) > MAX_DESCRIPTION_LENGTH:
        errors.append(
            f"description must be at most {MAX_DESCRIPTION_LENGTH} characters long"
        )


def _lint_permissions(value: object, errors: list[str], warnings: list[str]) -> None:
    if not isinstance(value, list):
        errors.append("permissions must be a list of known permission strings")
        return

    known = _known_permissions_text()
    for index, permission in enumerate(value):
        if not isinstance(permission, str):
            errors.append(f"permissions[{index}] must be a string")
            continue
        if permission not in KNOWN_CAPABILITIES:
            warnings.append(
                f"permissions[{index}] uses unknown permission {permission!r}; "
                f"known permissions are: {known}"
            )


def _lint_entrypoint(data: dict[str, Any], errors: list[str]) -> None:
    if "entrypoint" in data:
        field_name = "entrypoint"
        value = data["entrypoint"]
    elif "entry_point" in data:
        field_name = "entry_point"
        value = data["entry_point"]
    else:
        return

    if not isinstance(value, str) or ENTRY_POINT_PATTERN.fullmatch(value) is None:
        errors.append(
            f"{field_name} must use 'module:attr' format, with optional dotted "
            "module and attribute paths"
        )


def lint_manifest(data: dict[str, Any]) -> LintReport:
    """Validate a plugin manifest dictionary and return a structured report.

    The linter checks the authoring-required fields (``name``, ``version`` and
    ``description``), validates the lowercase hyphenated plugin name, SemVer
    version, description length, optional ``entrypoint`` format, and optional
    ``permissions`` list. Unknown permissions produce warnings rather than
    errors so forward-compatible manifests remain inspectable.

    Args:
        data: Manifest mapping to lint. The value is expected to be a ``dict``;
            other values are reported as a manifest error.

    Returns:
        A :class:`LintReport` containing blocking errors and non-blocking
        warnings. ``report.ok`` is ``True`` exactly when ``report.errors`` is
        empty.
    """
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(data, dict):
        errors.append(
            f"manifest must be a dictionary, got {type(data).__name__}"
        )
        return LintReport(errors=errors, warnings=warnings)

    for field_name in _REQUIRED_FIELDS:
        if field_name not in data or data[field_name] is None:
            errors.append(f"missing required field: {field_name}")

    if "name" in data and data["name"] is not None:
        _lint_name(data["name"], errors)
    if "version" in data and data["version"] is not None:
        _lint_version(data["version"], errors)
    if "description" in data and data["description"] is not None:
        _lint_description(data["description"], errors)

    if "permissions" in data:
        _lint_permissions(data["permissions"], errors, warnings)

    _lint_entrypoint(data, errors)

    return LintReport(errors=errors, warnings=warnings)


def scaffold_manifest(name: str, description: str) -> dict[str, Any]:
    """Create a compliant starter plugin manifest dictionary.

    Args:
        name: Plugin name in lowercase hyphenated form (for example,
            ``"csv-cleaner"``).
        description: Human-readable summary between 3 and 280 characters.

    Returns:
        A new manifest dictionary with a ``0.1.0`` version, a default
        ``module:attr`` entrypoint, and an empty permission list.

    Raises:
        ValueError: If ``name`` is not a valid lowercase hyphenated plugin name
            or ``description`` is not a string with an acceptable length.
    """
    if not isinstance(name, str) or PLUGIN_NAME_PATTERN.fullmatch(name) is None:
        raise ValueError(
            "name must be a lowercase hyphenated string (for example 'csv-cleaner')"
        )
    if not isinstance(description, str):
        raise ValueError("description must be a string")
    normalized_description = description.strip()
    if len(normalized_description) < MIN_DESCRIPTION_LENGTH:
        raise ValueError(
            f"description must be at least {MIN_DESCRIPTION_LENGTH} characters long"
        )
    if len(normalized_description) > MAX_DESCRIPTION_LENGTH:
        raise ValueError(
            f"description must be at most {MAX_DESCRIPTION_LENGTH} characters long"
        )

    module_name = name.replace("-", "_")
    return {
        "name": name,
        "version": "0.1.0",
        "description": normalized_description,
        "entrypoint": f"{module_name}:plugin",
        "permissions": [],
    }


def format_lint_report(report: LintReport) -> str:
    """Render a lint report as a concise, human-readable multi-line string.

    Args:
        report: The :class:`LintReport` to format.

    Returns:
        Text containing the overall status, counts, and indented error and
        warning entries.

    Raises:
        TypeError: If ``report`` is not a :class:`LintReport` instance.
    """
    if not isinstance(report, LintReport):
        raise TypeError("report must be a LintReport instance")

    status = "PASSED" if report.ok else "FAILED"
    lines = [
        f"Plugin manifest lint {status}: "
        f"{len(report.errors)} error(s), {len(report.warnings)} warning(s)"
    ]
    if report.errors:
        lines.append("Errors:")
        lines.extend(f"  - {error}" for error in report.errors)
    if report.warnings:
        lines.append("Warnings:")
        lines.extend(f"  - {warning}" for warning in report.warnings)
    if not report.errors and not report.warnings:
        lines.append("No issues found.")
    return "\n".join(lines)

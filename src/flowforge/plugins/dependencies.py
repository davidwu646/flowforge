"""Plugin dependency declarations, version constraints, and resolution."""

from __future__ import annotations

import heapq
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, TypeAlias

from .errors import PluginError
from .manifest import PLUGIN_NAME_PATTERN, SEMVER_PATTERN, PluginManifest

ISSUE_DUPLICATE_PLUGIN = "duplicate_plugin"
ISSUE_MISSING_DEPENDENCY = "missing_dependency"
ISSUE_SELF_DEPENDENCY = "self_dependency"
ISSUE_UNSATISFIED_VERSION = "unsatisfied_version"
ISSUE_DEPENDENCY_CYCLE = "dependency_cycle"
ISSUE_INVALID_CONSTRAINT = "invalid_constraint"

SKIP_REASON_MISSING = "missing"
SKIP_REASON_UNSATISFIED_VERSION = "unsatisfied_version"

_CONSTRAINT_CLAUSE_PATTERN = re.compile(
    r"^(?P<operator>>=|<=|~=|==|>|<)?\s*(?P<version>.*)$"
)
_CONSTRAINT_OPERATORS = frozenset({"==", ">=", ">", "<=", "<", "~=", "*"})

_SemVerKey: TypeAlias = tuple[
    int,
    int,
    int,
    int,
    tuple[tuple[int, int | str], ...],
]


@dataclass(frozen=True, slots=True)
class _SemVer:
    """Internal representation of a validated semantic version."""

    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class ConstraintClause:
    """One atomic semantic-version constraint.

    ``operator`` is one of ``==``, ``>=``, ``>``, ``<=``, ``<``, ``~=``, or
    ``*``. ``version`` is ``None`` only for the wildcard operator.
    """

    operator: str
    version: str | None = None

    def __post_init__(self) -> None:
        if self.operator not in _CONSTRAINT_OPERATORS:
            raise ValueError(f"Unsupported constraint operator: {self.operator!r}")
        if self.operator == "*":
            if self.version is not None:
                raise ValueError("Wildcard constraint clauses cannot include a version")
        elif self.version is None:
            raise ValueError("Constraint clauses must include a version")


@dataclass(frozen=True, slots=True)
class VersionConstraint:
    """Parsed conjunction of semantic-version constraint clauses."""

    raw: str
    clauses: tuple[ConstraintClause, ...]

    def __str__(self) -> str:
        """Return the original normalized constraint text."""

        return self.raw


@dataclass(frozen=True, slots=True)
class PluginDependencyIssue:
    """Structured description of one plugin dependency resolution failure."""

    code: str
    message: str
    plugin: str | None = None
    dependency: str | None = None
    constraint: str | None = None
    actual_version: str | None = None
    cycle_path: tuple[str, ...] = ()

    @property
    def requirement(self) -> str | None:
        """Return the required version constraint, when relevant."""

        return self.constraint

    @property
    def actual(self) -> str | None:
        """Return the actual dependency version, when relevant."""

        return self.actual_version

    @property
    def cycle(self) -> tuple[str, ...]:
        """Return the reported dependency cycle path, when relevant."""

        return self.cycle_path

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of this issue."""

        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
        }
        if self.plugin is not None:
            payload["plugin"] = self.plugin
        if self.dependency is not None:
            payload["dependency"] = self.dependency
        if self.constraint is not None:
            payload["constraint"] = self.constraint
        if self.actual_version is not None:
            payload["actual_version"] = self.actual_version
        if self.cycle_path:
            payload["cycle_path"] = list(self.cycle_path)
        return payload


@dataclass(frozen=True, slots=True)
class SkippedDependency:
    """An optional dependency edge skipped during successful resolution."""

    owner: str
    dependency: "PluginDependency"
    reason: str
    actual_version: str | None = None

    @property
    def plugin(self) -> str:
        """Return the plugin that declared the skipped dependency."""

        return self.owner

    @property
    def name(self) -> str:
        """Return the name of the skipped dependency."""

        return self.dependency.name

    @property
    def constraint(self) -> str:
        """Return the skipped dependency's version constraint."""

        return self.dependency.constraint

    @property
    def optional(self) -> bool:
        """Return whether the skipped dependency was declared optional."""

        return self.dependency.optional

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of this skipped edge."""

        payload: dict[str, Any] = {
            "owner": self.owner,
            "dependency": self.dependency.name,
            "constraint": self.dependency.constraint,
            "optional": self.dependency.optional,
            "reason": self.reason,
        }
        if self.actual_version is not None:
            payload["actual_version"] = self.actual_version
        return payload


@dataclass(frozen=True, slots=True)
class PluginDependencyResult:
    """Deterministic result of resolving plugin dependencies."""

    order: tuple[str, ...]
    layers: tuple[tuple[str, ...], ...]
    skipped: tuple[SkippedDependency, ...] = ()

    @property
    def installation_order(self) -> tuple[str, ...]:
        """Return the deterministic plugin installation and enable order."""

        return self.order

    @property
    def levels(self) -> tuple[tuple[str, ...], ...]:
        """Return names grouped into dependency depth layers."""

        return self.layers

    @property
    def skipped_dependencies(self) -> tuple[SkippedDependency, ...]:
        """Return optional dependency edges that were skipped."""

        return self.skipped

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the resolution result."""

        return {
            "order": list(self.order),
            "layers": [list(layer) for layer in self.layers],
            "skipped": [entry.to_dict() for entry in self.skipped],
        }


class PluginDependencyError(PluginError):
    """Base class for plugin dependency failures carrying structured issues."""

    code = "PLUGIN_DEPENDENCY_ERROR"

    def __init__(
        self,
        issues: Iterable[PluginDependencyIssue],
        *,
        message: str | None = None,
    ) -> None:
        collected = tuple(issues)
        if not collected:
            raise ValueError("PluginDependencyError requires at least one issue")
        self.issues = collected
        if message is None:
            if len(collected) == 1:
                message = collected[0].message
            else:
                summary = "; ".join(issue.message for issue in collected)
                message = (
                    f"Plugin dependency resolution failed with "
                    f"{len(collected)} issues: {summary}"
                )
        super().__init__(
            message,
            details={
                "issue_count": len(collected),
                "issues": [issue.to_dict() for issue in collected],
            },
        )


class PluginDependencyResolutionError(PluginDependencyError):
    """Raised when plugin dependencies cannot be resolved."""

    code = "PLUGIN_DEPENDENCY_RESOLUTION_ERROR"


PluginResolutionError = PluginDependencyResolutionError


class PluginConstraintError(PluginDependencyError, ValueError):
    """Raised when a plugin version constraint has invalid syntax."""

    code = "PLUGIN_CONSTRAINT_ERROR"

    def __init__(self, constraint: object, *, reason: str | None = None) -> None:
        rendered = constraint if isinstance(constraint, str) else repr(constraint)
        self.constraint = rendered
        self.reason = reason
        message = f"Invalid plugin version constraint: {rendered!r}"
        if reason is not None:
            message = f"{message} ({reason})"
        issue = PluginDependencyIssue(
            code=ISSUE_INVALID_CONSTRAINT,
            message=message,
            constraint=rendered,
        )
        super().__init__([issue], message=message)


class PluginVersionError(PluginDependencyError, ValueError):
    """Raised when a semantic version string is invalid."""

    code = "PLUGIN_VERSION_ERROR"

    def __init__(self, version: object) -> None:
        rendered = version if isinstance(version, str) else repr(version)
        self.version = rendered
        message = f"Invalid semantic version: {rendered!r}"
        issue = PluginDependencyIssue(code="invalid_version", message=message)
        super().__init__([issue], message=message)


@dataclass(frozen=True, slots=True, init=False)
class PluginDependency:
    """Declare one plugin's dependency on another plugin.

    Args:
        name: Lowercase, hyphen-separated name of the required plugin.
        constraint: Version constraint expression. The default ``"*"`` accepts
            any valid semantic version.
        optional: When true, a missing or version-incompatible dependency is
            recorded as skipped instead of failing resolution.
        plugin: Keyword alias for ``name``.
        version_constraint: Keyword alias for ``constraint``.

    Constraint syntax is validated by :func:`parse_constraint` or during
    dependency resolution, where malformed constraints are aggregated with
    other dependency issues.
    """

    name: str
    constraint: str = "*"
    optional: bool = False

    def __init__(
        self,
        name: str | None = None,
        constraint: str = "*",
        optional: bool = False,
        *,
        plugin: str | None = None,
        version_constraint: str | None = None,
    ) -> None:
        if name is not None and plugin is not None:
            raise TypeError("Specify either name or plugin, not both")
        resolved_name = name if name is not None else plugin
        if resolved_name is None:
            raise TypeError("PluginDependency requires a plugin name")
        if version_constraint is not None:
            if constraint != "*" and constraint != version_constraint:
                raise TypeError("Specify either constraint or version_constraint, not both")
            constraint = version_constraint
        if (
            not isinstance(resolved_name, str)
            or PLUGIN_NAME_PATTERN.fullmatch(resolved_name) is None
        ):
            rendered = resolved_name if isinstance(resolved_name, str) else repr(resolved_name)
            issue = PluginDependencyIssue(
                code="invalid_dependency_name",
                message=f"Invalid plugin dependency name: {rendered!r}",
                dependency=rendered if isinstance(resolved_name, str) else None,
            )
            raise PluginDependencyError([issue])
        if not isinstance(constraint, str):
            raise TypeError("PluginDependency constraint must be a string")
        if not isinstance(optional, bool):
            raise TypeError("PluginDependency optional flag must be a bool")
        object.__setattr__(self, "name", resolved_name)
        object.__setattr__(self, "constraint", constraint.strip())
        object.__setattr__(self, "optional", optional)

    @property
    def plugin(self) -> str:
        """Return the dependency plugin name as an alias for ``name``."""

        return self.name

    @property
    def version_constraint(self) -> str:
        """Return the constraint string as an alias for ``constraint``."""

        return self.constraint


def _parse_semver(version: object) -> _SemVer:
    """Parse and validate a strict three-part semantic version."""

    if not isinstance(version, str):
        raise PluginVersionError(version)
    match = SEMVER_PATTERN.fullmatch(version)
    if match is None:
        raise PluginVersionError(version)
    prerelease = match.group(4)
    return _SemVer(
        major=int(match.group(1)),
        minor=int(match.group(2)),
        patch=int(match.group(3)),
        prerelease=tuple(prerelease.split(".")) if prerelease is not None else None,
    )


def _semver_key(version: _SemVer) -> _SemVerKey:
    """Return a comparable key implementing Semantic Versioning precedence."""

    if version.prerelease is None:
        return (version.major, version.minor, version.patch, 1, ())
    prerelease_key: tuple[tuple[int, int | str], ...] = tuple(
        (0, int(identifier)) if identifier.isdigit() else (1, identifier)
        for identifier in version.prerelease
    )
    return (version.major, version.minor, version.patch, 0, prerelease_key)


def parse_constraint(constraint: str) -> VersionConstraint:
    """Parse and validate a plugin version constraint expression.

    Supported forms are ``*``, exact semantic versions (with optional ``==``),
    ``>=``, ``>``, ``<=``, ``<``, ``~=`` compatible releases, and comma-separated
    conjunctions such as ``">=1.2.0, <2.0.0"``. ``~=X.Y.Z`` is equivalent to
    ``>=X.Y.Z, <X.(Y+1).0``.

    Args:
        constraint: Version constraint text to parse.

    Returns:
        The parsed immutable :class:`VersionConstraint`.

    Raises:
        PluginConstraintError: If the constraint is not a valid expression.
    """

    if not isinstance(constraint, str):
        raise PluginConstraintError(constraint, reason="constraint must be a string")
    raw = constraint.strip()
    if not raw:
        raise PluginConstraintError(constraint, reason="constraint cannot be empty")

    clauses: list[ConstraintClause] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            raise PluginConstraintError(constraint, reason="empty constraint clause")
        if token == "*":
            clauses.append(ConstraintClause(operator="*", version=None))
            continue
        match = _CONSTRAINT_CLAUSE_PATTERN.fullmatch(token)
        if match is None:
            raise PluginConstraintError(constraint, reason="invalid clause syntax")
        operator = match.group("operator") or "=="
        version_text = match.group("version").strip()
        if not version_text or SEMVER_PATTERN.fullmatch(version_text) is None:
            raise PluginConstraintError(constraint, reason="invalid semantic version")
        clauses.append(ConstraintClause(operator=operator, version=version_text))

    return VersionConstraint(raw=raw, clauses=tuple(clauses))


def satisfies(version: str, constraint: str | VersionConstraint) -> bool:
    """Return whether a semantic version satisfies a plugin constraint.

    Comparisons follow Semantic Versioning precedence. Build metadata is
    ignored, numeric prerelease identifiers compare numerically, alphanumeric
    identifiers compare lexically, and a stable release has higher precedence
    than any prerelease with the same major, minor, and patch numbers.

    Args:
        version: Semantic version string to test.
        constraint: Constraint string or a value returned by
            :func:`parse_constraint`.

    Returns:
        ``True`` when all clauses in the constraint are satisfied.

    Raises:
        PluginConstraintError: If ``constraint`` is syntactically invalid.
        PluginVersionError: If ``version`` is not a valid semantic version.
    """

    parsed_version = _parse_semver(version)
    parsed_constraint = (
        constraint
        if isinstance(constraint, VersionConstraint)
        else parse_constraint(constraint)
    )
    version_key = _semver_key(parsed_version)

    for clause in parsed_constraint.clauses:
        if clause.operator == "*":
            continue
        assert clause.version is not None
        bound = _parse_semver(clause.version)
        bound_key = _semver_key(bound)
        if clause.operator == "==":
            if version_key != bound_key:
                return False
        elif clause.operator == ">=":
            if version_key < bound_key:
                return False
        elif clause.operator == ">":
            if version_key <= bound_key:
                return False
        elif clause.operator == "<=":
            if version_key > bound_key:
                return False
        elif clause.operator == "<":
            if version_key >= bound_key:
                return False
        elif clause.operator == "~=":
            upper_key = _semver_key(_SemVer(bound.major, bound.minor + 1, 0))
            if version_key < bound_key or version_key >= upper_key:
                return False
        else:  # pragma: no cover - guarded by ConstraintClause validation
            raise PluginConstraintError(parsed_constraint.raw, reason="unsupported operator")
    return True


def _canonical_cycle(nodes: list[str]) -> tuple[str, ...]:
    """Rotate a simple cycle to start at its lexicographically smallest node."""

    start = min(range(len(nodes)), key=nodes.__getitem__)
    rotated = tuple(nodes[start:] + nodes[:start])
    return (*rotated, rotated[0])


def _find_dependency_cycles(graph: Mapping[str, set[str]]) -> tuple[tuple[str, ...], ...]:
    """Find deterministic dependency cycles using iterative depth-first search."""

    state: dict[str, int] = {name: 0 for name in graph}
    cycles: set[tuple[str, ...]] = set()

    for start in sorted(graph):
        if state[start] != 0:
            continue
        state[start] = 1
        path = [start]
        stack: list[tuple[str, list[str], int]] = [(start, sorted(graph[start]), 0)]
        while stack:
            node, neighbors, position = stack[-1]
            if position >= len(neighbors):
                state[node] = 2
                stack.pop()
                path.pop()
                continue
            neighbor = neighbors[position]
            stack[-1] = (node, neighbors, position + 1)
            neighbor_state = state.get(neighbor, 0)
            if neighbor_state == 0:
                state[neighbor] = 1
                path.append(neighbor)
                stack.append((neighbor, sorted(graph[neighbor]), 0))
            elif neighbor_state == 1:
                cycle_start = path.index(neighbor)
                cycles.add(_canonical_cycle(path[cycle_start:]))

    return tuple(sorted(cycles))


def _topological_layers(
    graph: Mapping[str, set[str]],
) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    """Return a deterministic depth-layered topological ordering of a DAG."""

    remaining = {name: len(dependencies) for name, dependencies in graph.items()}
    dependents: dict[str, set[str]] = {name: set() for name in graph}
    for name, dependencies in graph.items():
        for dependency in dependencies:
            dependents[dependency].add(name)

    depth = {name: 0 for name in graph}
    ready = [name for name in graph if remaining[name] == 0]
    heapq.heapify(ready)
    processed = 0

    while ready:
        name = heapq.heappop(ready)
        processed += 1
        for dependent in dependents[name]:
            depth[dependent] = max(depth[dependent], depth[name] + 1)
            remaining[dependent] -= 1
            if remaining[dependent] == 0:
                heapq.heappush(ready, dependent)

    if processed != len(graph):  # pragma: no cover - cycles are checked first
        raise RuntimeError("Cannot topologically sort a graph containing a cycle")

    grouped: dict[int, list[str]] = defaultdict(list)
    for name, level in depth.items():
        grouped[level].append(name)
    layers = tuple(tuple(sorted(grouped[level])) for level in sorted(grouped))
    order = tuple(name for layer in layers for name in layer)
    return order, layers


def resolve_plugin_dependencies(
    manifests: Iterable[PluginManifest] | Mapping[str, PluginManifest],
    dependencies: Mapping[str, Iterable[PluginDependency] | PluginDependency],
) -> PluginDependencyResult:
    """Resolve plugin dependency order and report all dependency failures.

    Dependencies are ordered before their dependents. Nodes at the same
    transitive dependency depth are sorted by plugin name, making the output
    deterministic regardless of manifest or mapping iteration order.

    All duplicate names, self-dependencies, missing dependencies, version
    mismatches, invalid constraints, and dependency cycles are collected before
    a single :class:`PluginDependencyResolutionError` is raised. Missing or
    version-incompatible dependencies declared with ``optional=True`` are
    recorded in :attr:`PluginDependencyResult.skipped` and their edges are
    omitted from ordering and cycle checks.

    Args:
        manifests: Plugin manifests to resolve, either as an iterable or as a
            mapping whose values are manifests.
        dependencies: Mapping from a plugin name to its dependency declarations.

    Returns:
        A :class:`PluginDependencyResult` containing the deterministic order,
        dependency layers, and skipped optional edges.

    Raises:
        PluginDependencyResolutionError: If any dependency issues are found.
    """

    manifest_items = (
        list(manifests.values()) if isinstance(manifests, Mapping) else list(manifests)
    )
    manifests_by_name: dict[str, list[PluginManifest]] = defaultdict(list)
    for manifest in sorted(manifest_items, key=lambda item: (item.name, item.version)):
        manifests_by_name[manifest.name].append(manifest)

    issues: list[PluginDependencyIssue] = []
    resolved_manifests: dict[str, PluginManifest] = {}
    for name in sorted(manifests_by_name):
        versions = manifests_by_name[name]
        resolved_manifests[name] = versions[0]
        if len(versions) > 1:
            version_text = ", ".join(manifest.version for manifest in versions)
            issues.append(
                PluginDependencyIssue(
                    code=ISSUE_DUPLICATE_PLUGIN,
                    message=f"Duplicate plugin manifests for {name!r}: {version_text}",
                    plugin=name,
                )
            )

    graph: dict[str, set[str]] = {name: set() for name in resolved_manifests}
    skipped: list[SkippedDependency] = []

    for owner in sorted(resolved_manifests):
        raw_dependencies = dependencies.get(owner, ())
        if isinstance(raw_dependencies, PluginDependency):
            dependency_items: tuple[PluginDependency, ...] = (raw_dependencies,)
        else:
            dependency_items = tuple(raw_dependencies)
        for dependency in dependency_items:
            if not isinstance(dependency, PluginDependency):
                raise TypeError(
                    f"Dependencies for {owner!r} must be PluginDependency instances"
                )
        ordered_dependencies = sorted(
            dependency_items,
            key=lambda item: (item.name, item.constraint, item.optional),
        )

        for dependency in ordered_dependencies:
            if dependency.name == owner:
                issues.append(
                    PluginDependencyIssue(
                        code=ISSUE_SELF_DEPENDENCY,
                        message=f"Plugin {owner!r} cannot depend on itself",
                        plugin=owner,
                        dependency=dependency.name,
                        constraint=dependency.constraint,
                    )
                )
                continue

            try:
                parsed_constraint = parse_constraint(dependency.constraint)
            except PluginConstraintError:
                issues.append(
                    PluginDependencyIssue(
                        code=ISSUE_INVALID_CONSTRAINT,
                        message=(
                            f"Plugin {owner!r} declares invalid constraint "
                            f"{dependency.constraint!r} for {dependency.name!r}"
                        ),
                        plugin=owner,
                        dependency=dependency.name,
                        constraint=dependency.constraint,
                    )
                )
                continue

            target = resolved_manifests.get(dependency.name)
            if target is None:
                if dependency.optional:
                    skipped.append(
                        SkippedDependency(
                            owner=owner,
                            dependency=dependency,
                            reason=SKIP_REASON_MISSING,
                        )
                    )
                else:
                    issues.append(
                        PluginDependencyIssue(
                            code=ISSUE_MISSING_DEPENDENCY,
                            message=(
                                f"Plugin {owner!r} requires missing plugin "
                                f"{dependency.name!r} ({dependency.constraint})"
                            ),
                            plugin=owner,
                            dependency=dependency.name,
                            constraint=dependency.constraint,
                        )
                    )
                continue

            if not satisfies(target.version, parsed_constraint):
                if dependency.optional:
                    skipped.append(
                        SkippedDependency(
                            owner=owner,
                            dependency=dependency,
                            reason=SKIP_REASON_UNSATISFIED_VERSION,
                            actual_version=target.version,
                        )
                    )
                else:
                    issues.append(
                        PluginDependencyIssue(
                            code=ISSUE_UNSATISFIED_VERSION,
                            message=(
                                f"Plugin {owner!r} requires {dependency.name!r} "
                                f"{dependency.constraint}, but version "
                                f"{target.version} is available"
                            ),
                            plugin=owner,
                            dependency=dependency.name,
                            constraint=dependency.constraint,
                            actual_version=target.version,
                        )
                    )
                    graph[owner].add(dependency.name)
                continue

            graph[owner].add(dependency.name)

    for cycle in _find_dependency_cycles(graph):
        path = " -> ".join(cycle)
        issues.append(
            PluginDependencyIssue(
                code=ISSUE_DEPENDENCY_CYCLE,
                message=f"Dependency cycle detected: {path}",
                plugin=cycle[0],
                dependency=cycle[1] if len(cycle) > 1 else None,
                cycle_path=cycle,
            )
        )

    if issues:
        raise PluginDependencyResolutionError(issues)

    order, layers = _topological_layers(graph)
    sorted_skipped = tuple(
        sorted(
            skipped,
            key=lambda item: (
                item.owner,
                item.dependency.name,
                item.dependency.constraint,
                item.reason,
            ),
        )
    )
    return PluginDependencyResult(order=order, layers=layers, skipped=sorted_skipped)


__all__ = [
    "ConstraintClause",
    "ISSUE_DEPENDENCY_CYCLE",
    "ISSUE_DUPLICATE_PLUGIN",
    "ISSUE_INVALID_CONSTRAINT",
    "ISSUE_MISSING_DEPENDENCY",
    "ISSUE_SELF_DEPENDENCY",
    "ISSUE_UNSATISFIED_VERSION",
    "PluginConstraintError",
    "PluginDependency",
    "PluginDependencyError",
    "PluginDependencyIssue",
    "PluginDependencyResolutionError",
    "PluginDependencyResult",
    "PluginResolutionError",
    "PluginVersionError",
    "SKIP_REASON_MISSING",
    "SKIP_REASON_UNSATISFIED_VERSION",
    "SkippedDependency",
    "VersionConstraint",
    "parse_constraint",
    "resolve_plugin_dependencies",
    "satisfies",
]

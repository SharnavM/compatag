from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from collections.abc import Iterable
from enum import StrEnum

from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict

from compatag.target_resolver import (
    DistributionMetadataSource,
    ResolutionLimits,
    TargetResolutionInputError,
    TargetResolutionResult,
    TargetResolutionStatus,
    resolve_target,
)
from compatag.targets import TargetEnvironment


class GraphConstructionError(ValueError):
    """A resolved graph contains inconsistent or missing information."""


class MigrationOutcome(StrEnum):
    UNCHANGED = "unchanged"
    CHANGED = "changed"
    IMPROVEMENT = "improvement"
    REGRESSION = "regression"
    MIXED = "mixed"
    BOTH_UNRESOLVABLE = "both_unresolvable"
    INDETERMINATE = "indeterminate"
    LIMIT_REACHED = "limit_reached"


class ChangeKind(StrEnum):
    ADDED = "added"
    REMOVED = "removed"
    MODIFIED = "modified"


class EdgeChangeKind(StrEnum):
    ADDED = "added"
    REMOVED = "removed"


class DependencyTrace(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    is_root: bool
    parents: tuple[str, ...]
    example_path: tuple[str, ...]


class ResolvedDependencyGraph(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    roots: tuple[str, ...]
    packages: tuple[str, ...]
    edges: tuple[tuple[str, str], ...]
    traces: tuple[DependencyTrace, ...]

    def trace_for(self, name: str) -> DependencyTrace:
        for trace in self.traces:
            if trace.name == name:
                return trace

        raise KeyError(f"package {name!r} is not in the graph")


class ResolvedPackageChange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    kind: ChangeKind

    before_version: str | None = None
    after_version: str | None = None
    version_changed: bool = False

    before_artifact: str | None = None
    after_artifact: str | None = None
    before_sha256: str | None = None
    after_sha256: str | None = None
    artifact_changed: bool = False

    before_extras: tuple[str, ...] = ()
    after_extras: tuple[str, ...] = ()
    extras_changed: bool = False

    before_is_root: bool | None = None
    after_is_root: bool | None = None
    root_membership_changed: bool = False

    before_parents: tuple[str, ...] = ()
    after_parents: tuple[str, ...] = ()
    parents_changed: bool = False

    before_path: tuple[str, ...] | None = None
    after_path: tuple[str, ...] | None = None

    before_source_build_required: bool | None = None
    after_source_build_required: bool | None = None
    source_build_risk_changed: bool = False

    before_metadata_hash_verified: bool | None = None
    after_metadata_hash_verified: bool | None = None
    metadata_verification_changed: bool = False


class DependencyEdgeChange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: EdgeChangeKind
    parent: str
    child: str
    dependency_path: tuple[str, ...]


_EVIDENCE_SCOPE = (
    "Results compare published distribution artifacts and declared "
    "dependencies. Package installation, source builds, and runtime "
    "behavior have not been verified."
)


class ResolvedTargetComparison(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: MigrationOutcome
    from_resolution: TargetResolutionResult
    to_resolution: TargetResolutionResult

    from_graph: ResolvedDependencyGraph | None = None
    to_graph: ResolvedDependencyGraph | None = None

    package_changes: tuple[ResolvedPackageChange, ...] = ()
    edge_changes: tuple[DependencyEdgeChange, ...] = ()

    source_build_introduced: tuple[str, ...] = ()
    source_build_removed: tuple[str, ...] = ()

    notes: tuple[str, ...] = ()
    evidence_scope: str = _EVIDENCE_SCOPE


def build_dependency_graph(
    resolution: TargetResolutionResult,
) -> ResolvedDependencyGraph:
    """Build a rooted, cycle-safe graph from a complete resolution."""

    if resolution.status is not TargetResolutionStatus.SOLVED:
        raise GraphConstructionError("dependency graphs require a solved resolution")

    package_names = tuple(package.name for package in resolution.selected)
    package_set = set(package_names)

    if len(package_set) != len(package_names):
        raise GraphConstructionError("resolution contains duplicate package names")

    roots = tuple(sorted(set(resolution.roots)))

    if package_set and not roots:
        raise GraphConstructionError("resolved packages have no recorded root requirements")

    unknown_roots = set(roots) - package_set

    if unknown_roots:
        raise GraphConstructionError(
            "root packages are absent from the resolution: " + ", ".join(sorted(unknown_roots))
        )

    edges = tuple(sorted(set(resolution.edges)))

    children: dict[str, set[str]] = defaultdict(set)
    parents: dict[str, set[str]] = defaultdict(set)

    for parent, child in edges:
        if parent not in package_set or child not in package_set:
            raise GraphConstructionError(
                f"dependency edge {parent!r} -> {child!r} references an unresolved package"
            )

        children[parent].add(child)
        parents[child].add(parent)

    paths: dict[str, tuple[str, ...]] = {root: (root,) for root in roots}

    pending: deque[str] = deque(roots)

    while pending:
        parent = pending.popleft()

        for child in sorted(children[parent]):
            if child in paths:
                continue

            paths[child] = (*paths[parent], child)
            pending.append(child)

    unreachable = package_set - paths.keys()

    if unreachable:
        raise GraphConstructionError(
            "resolved packages cannot be reached from a root: " + ", ".join(sorted(unreachable))
        )

    traces = tuple(
        DependencyTrace(
            name=name,
            is_root=name in roots,
            parents=tuple(sorted(parents[name])),
            example_path=paths[name],
        )
        for name in sorted(package_set)
    )

    return ResolvedDependencyGraph(
        roots=roots,
        packages=tuple(sorted(package_set)),
        edges=edges,
        traces=traces,
    )


def _versions_differ(
    before: str,
    after: str,
) -> bool:
    try:
        return Version(before) != Version(after)
    except InvalidVersion as exc:
        raise GraphConstructionError(f"invalid resolved version: {before!r} or {after!r}") from exc


def _package_changes(
    before: TargetResolutionResult,
    after: TargetResolutionResult,
    before_graph: ResolvedDependencyGraph,
    after_graph: ResolvedDependencyGraph,
) -> tuple[ResolvedPackageChange, ...]:
    old_packages = {package.name: package for package in before.selected}
    new_packages = {package.name: package for package in after.selected}

    old_traces = {trace.name: trace for trace in before_graph.traces}
    new_traces = {trace.name: trace for trace in after_graph.traces}

    changes: list[ResolvedPackageChange] = []

    for name in sorted(old_packages.keys() | new_packages.keys()):
        old = old_packages.get(name)
        new = new_packages.get(name)

        old_trace = old_traces.get(name)
        new_trace = new_traces.get(name)

        if old is None:
            kind = ChangeKind.ADDED
        elif new is None:
            kind = ChangeKind.REMOVED
        else:
            kind = ChangeKind.MODIFIED

        old_identity = (
            (
                old.artifact.filename,
                old.artifact.kind,
                tuple(sorted(old.artifact.hashes.items())),
            )
            if old is not None
            else None
        )

        new_identity = (
            (
                new.artifact.filename,
                new.artifact.kind,
                tuple(sorted(new.artifact.hashes.items())),
            )
            if new is not None
            else None
        )

        has_both = old is not None and new is not None

        version_changed = (
            _versions_differ(old.version, new.version)
            if has_both and old is not None and new is not None
            else False
        )

        artifact_changed = old_identity != new_identity if has_both else False

        extras_changed = (
            old.extras != new.extras if has_both and old is not None and new is not None else False
        )

        root_membership_changed = (
            old_trace.is_root != new_trace.is_root
            if old_trace is not None and new_trace is not None
            else False
        )

        parents_changed = (
            old_trace.parents != new_trace.parents
            if old_trace is not None and new_trace is not None
            else False
        )

        source_build_risk_changed = (
            old.source_build_required != new.source_build_required
            if has_both and old is not None and new is not None
            else False
        )

        metadata_verification_changed = (
            old.metadata_hash_verified != new.metadata_hash_verified
            if has_both and old is not None and new is not None
            else False
        )

        if kind is ChangeKind.MODIFIED and not any(
            (
                version_changed,
                artifact_changed,
                extras_changed,
                root_membership_changed,
                parents_changed,
                source_build_risk_changed,
                metadata_verification_changed,
            )
        ):
            continue

        changes.append(
            ResolvedPackageChange(
                name=name,
                kind=kind,
                before_version=old.version if old is not None else None,
                after_version=new.version if new is not None else None,
                version_changed=version_changed,
                before_artifact=(old.artifact.filename if old is not None else None),
                after_artifact=(new.artifact.filename if new is not None else None),
                before_sha256=(old.artifact.hashes.get("sha256") if old is not None else None),
                after_sha256=(new.artifact.hashes.get("sha256") if new is not None else None),
                artifact_changed=artifact_changed,
                before_extras=old.extras if old is not None else (),
                after_extras=new.extras if new is not None else (),
                extras_changed=extras_changed,
                before_is_root=(old_trace.is_root if old_trace is not None else None),
                after_is_root=(new_trace.is_root if new_trace is not None else None),
                root_membership_changed=root_membership_changed,
                before_parents=(old_trace.parents if old_trace is not None else ()),
                after_parents=(new_trace.parents if new_trace is not None else ()),
                parents_changed=parents_changed,
                before_path=(old_trace.example_path if old_trace is not None else None),
                after_path=(new_trace.example_path if new_trace is not None else None),
                before_source_build_required=(
                    old.source_build_required if old is not None else None
                ),
                after_source_build_required=(
                    new.source_build_required if new is not None else None
                ),
                source_build_risk_changed=source_build_risk_changed,
                before_metadata_hash_verified=(
                    old.metadata_hash_verified if old is not None else None
                ),
                after_metadata_hash_verified=(
                    new.metadata_hash_verified if new is not None else None
                ),
                metadata_verification_changed=metadata_verification_changed,
            )
        )

    return tuple(changes)


def _edge_changes(
    before: ResolvedDependencyGraph,
    after: ResolvedDependencyGraph,
) -> tuple[DependencyEdgeChange, ...]:
    old_edges = set(before.edges)
    new_edges = set(after.edges)

    changes: list[DependencyEdgeChange] = []

    for parent, child in sorted(old_edges - new_edges):
        parent_path = before.trace_for(parent).example_path

        changes.append(
            DependencyEdgeChange(
                kind=EdgeChangeKind.REMOVED,
                parent=parent,
                child=child,
                dependency_path=(*parent_path, child),
            )
        )

    for parent, child in sorted(new_edges - old_edges):
        parent_path = after.trace_for(parent).example_path

        changes.append(
            DependencyEdgeChange(
                kind=EdgeChangeKind.ADDED,
                parent=parent,
                child=child,
                dependency_path=(*parent_path, child),
            )
        )

    return tuple(
        sorted(
            changes,
            key=lambda change: (
                change.parent,
                change.child,
                change.kind.value,
            ),
        )
    )


def compare_target_results(
    before: TargetResolutionResult,
    after: TargetResolutionResult,
) -> ResolvedTargetComparison:
    """Compare two independent resolution results."""

    notes: list[str] = []

    for label, resolution in (
        ("Source target", before),
        ("Destination target", after),
    ):
        if resolution.search_truncated:
            notes.append(
                f"{label}: candidate-version search was truncated; "
                "selected versions may differ from an exhaustive search."
            )

        if resolution.status is not TargetResolutionStatus.SOLVED:
            notes.append(f"{label}: resolution status is {resolution.status.value}.")

            notes.extend(f"{label}: {cause}" for cause in resolution.causes)

            notes.extend(f"{label}: {note}" for note in resolution.notes)

    statuses = (before.status, after.status)

    if TargetResolutionStatus.LIMIT_REACHED in statuses:
        outcome = MigrationOutcome.LIMIT_REACHED

    elif TargetResolutionStatus.INDETERMINATE in statuses:
        outcome = MigrationOutcome.INDETERMINATE

    elif statuses == (
        TargetResolutionStatus.CONFLICT,
        TargetResolutionStatus.CONFLICT,
    ):
        outcome = MigrationOutcome.BOTH_UNRESOLVABLE

    elif before.status is TargetResolutionStatus.CONFLICT:
        outcome = MigrationOutcome.IMPROVEMENT

    elif after.status is TargetResolutionStatus.CONFLICT:
        outcome = MigrationOutcome.REGRESSION

    else:
        outcome = None

    if outcome is not None:
        notes.append(
            "Package-level graph differences are available only when "
            "both target resolutions succeed."
        )

        return ResolvedTargetComparison(
            outcome=outcome,
            from_resolution=before,
            to_resolution=after,
            notes=tuple(notes),
        )

    before_graph = build_dependency_graph(before)
    after_graph = build_dependency_graph(after)

    packages = _package_changes(
        before,
        after,
        before_graph,
        after_graph,
    )

    edges = _edge_changes(before_graph, after_graph)

    old_source_builds = {
        package.name for package in before.selected if package.source_build_required
    }

    new_source_builds = {
        package.name for package in after.selected if package.source_build_required
    }

    introduced = tuple(sorted(new_source_builds - old_source_builds))
    removed = tuple(sorted(old_source_builds - new_source_builds))

    if introduced and removed:
        outcome = MigrationOutcome.MIXED
    elif introduced:
        outcome = MigrationOutcome.REGRESSION
    elif removed:
        outcome = MigrationOutcome.IMPROVEMENT
    elif packages or edges:
        outcome = MigrationOutcome.CHANGED
    else:
        outcome = MigrationOutcome.UNCHANGED

    return ResolvedTargetComparison(
        outcome=outcome,
        from_resolution=before,
        to_resolution=after,
        from_graph=before_graph,
        to_graph=after_graph,
        package_changes=packages,
        edge_changes=edges,
        source_build_introduced=introduced,
        source_build_removed=removed,
        notes=tuple(notes),
    )


async def compare_resolved_targets(
    requirements: Iterable[str],
    from_target: TargetEnvironment,
    to_target: TargetEnvironment,
    source: DistributionMetadataSource,
    *,
    limits: ResolutionLimits | None = None,
) -> ResolvedTargetComparison:
    """Resolve two targets independently and compare their results."""

    if isinstance(requirements, (str, bytes)):
        raise TargetResolutionInputError("requirements must be a collection of requirement strings")

    root_requirements = tuple(requirements)

    before, after = await asyncio.gather(
        resolve_target(
            root_requirements,
            from_target,
            source,
            limits=limits,
        ),
        resolve_target(
            root_requirements,
            to_target,
            source,
            limits=limits,
        ),
    )

    return compare_target_results(before, after)

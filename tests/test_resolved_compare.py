from __future__ import annotations

from collections import defaultdict
from packaging.utils import canonicalize_name

import pytest

from compatag.distributions import (
    DistributionFile,
    DistributionKind,
    ProjectDistributions,
)
from compatag.metadata import DistributionMetadata
from compatag.resolved_compare import (
    ChangeKind,
    EdgeChangeKind,
    GraphConstructionError,
    MigrationOutcome,
    build_dependency_graph,
    compare_resolved_targets,
    compare_target_results,
)
from compatag.target_resolver import (
    ResolvedPackage,
    TargetResolutionInputError,
    TargetResolutionResult,
    TargetResolutionStatus,
)
from compatag.targets import TargetEnvironment


WINDOWS = TargetEnvironment(
    python_version="3.11",
    platform="win_amd64",
)

LINUX = TargetEnvironment(
    python_version="3.11",
    platform="manylinux_2_17_aarch64",
)


def package(
    name: str,
    version: str = "1.0",
    *,
    platform: str = "any",
    source_build: bool = False,
    extras: tuple[str, ...] = (),
    digest: str = "artifact-digest",
    verified: bool = True,
) -> ResolvedPackage:
    kind = DistributionKind.SDIST if source_build else DistributionKind.WHEEL

    filename = (
        f"{name}-{version}.tar.gz" if source_build else f"{name}-{version}-py3-none-{platform}.whl"
    )

    artifact = DistributionFile(
        filename=filename,
        url=f"https://files.pythonhosted.org/{filename}",
        version=version,
        kind=kind,
        hashes={"sha256": digest},
        metadata_available=True,
    )

    return ResolvedPackage(
        name=name,
        version=version,
        artifact=artifact,
        extras=extras,
        source_build_required=source_build,
        metadata_hash_verified=verified,
    )


def solved(
    target: TargetEnvironment,
    *packages: ResolvedPackage,
    roots: tuple[str, ...] = ("app",),
    edges: tuple[tuple[str, str], ...] = (),
    truncated: bool = False,
) -> TargetResolutionResult:
    return TargetResolutionResult(
        status=TargetResolutionStatus.SOLVED,
        target=target,
        roots=roots,
        selected=packages,
        edges=edges,
        search_truncated=truncated,
    )


def unsuccessful(
    target: TargetEnvironment,
    status: TargetResolutionStatus,
) -> TargetResolutionResult:
    return TargetResolutionResult(
        status=status,
        target=target,
        causes=("Cannot resolve the requested dependencies",),
    )


def test_identical_resolutions_are_unchanged() -> None:
    before = solved(
        WINDOWS,
        package("app"),
        package("shared"),
        edges=(("app", "shared"),),
    )
    after = solved(
        LINUX,
        package("app"),
        package("shared"),
        edges=(("app", "shared"),),
    )

    comparison = compare_target_results(before, after)

    assert comparison.outcome is MigrationOutcome.UNCHANGED
    assert comparison.package_changes == ()
    assert comparison.edge_changes == ()
    assert comparison.from_graph is not None
    assert comparison.to_graph is not None
    assert "runtime" in comparison.evidence_scope


def test_added_and_removed_transitive_packages() -> None:
    before = solved(
        WINDOWS,
        package("app"),
        package("old-helper"),
        edges=(("app", "old-helper"),),
    )
    after = solved(
        LINUX,
        package("app"),
        package("new-helper"),
        edges=(("app", "new-helper"),),
    )

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.CHANGED

    kinds = {change.name: change.kind for change in result.package_changes}

    assert kinds == {
        "new-helper": ChangeKind.ADDED,
        "old-helper": ChangeKind.REMOVED,
    }

    added = next(change for change in result.package_changes if change.name == "new-helper")

    removed = next(change for change in result.package_changes if change.name == "old-helper")

    assert added.after_path == ("app", "new-helper")
    assert added.before_path is None
    assert removed.before_path == ("app", "old-helper")
    assert removed.after_path is None


def test_added_and_removed_edges_include_dependency_paths() -> None:
    before = solved(
        WINDOWS,
        package("app"),
        package("middle"),
        package("leaf"),
        edges=(
            ("app", "middle"),
            ("middle", "leaf"),
        ),
    )

    after = solved(
        LINUX,
        package("app"),
        package("middle"),
        package("leaf"),
        edges=(
            ("app", "middle"),
            ("app", "leaf"),
        ),
    )

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.CHANGED
    assert len(result.edge_changes) == 2

    added = next(change for change in result.edge_changes if change.kind is EdgeChangeKind.ADDED)

    removed = next(
        change for change in result.edge_changes if change.kind is EdgeChangeKind.REMOVED
    )

    assert added.dependency_path == ("app", "leaf")
    assert removed.dependency_path == ("app", "middle", "leaf")

    leaf = next(change for change in result.package_changes if change.name == "leaf")

    assert leaf.parents_changed is True
    assert leaf.before_parents == ("middle",)
    assert leaf.after_parents == ("app",)


def test_version_and_artifact_changes() -> None:
    before = solved(
        WINDOWS,
        package("app", "1.0"),
    )

    after = solved(
        LINUX,
        package("app", "2.0", platform="manylinux_2_17_aarch64"),
    )

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.CHANGED
    assert len(result.package_changes) == 1

    change = result.package_changes[0]

    assert change.kind is ChangeKind.MODIFIED
    assert change.version_changed is True
    assert change.artifact_changed is True
    assert change.before_version == "1.0"
    assert change.after_version == "2.0"


def test_same_version_different_platform_wheel_is_neutral_change() -> None:
    before = solved(
        WINDOWS,
        package("app", platform="win_amd64"),
    )

    after = solved(
        LINUX,
        package("app", platform="manylinux_2_17_aarch64"),
    )

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.CHANGED
    assert result.package_changes[0].version_changed is False
    assert result.package_changes[0].artifact_changed is True
    assert result.source_build_introduced == ()


def test_equivalent_pep440_versions_do_not_count_as_version_change() -> None:
    before = solved(WINDOWS, package("app", "1.0"))
    after = solved(LINUX, package("app", "1.0.0"))

    result = compare_target_results(before, after)

    assert result.package_changes[0].version_changed is False
    assert result.package_changes[0].artifact_changed is True


def test_artifact_digest_change_is_detected() -> None:
    before = solved(
        WINDOWS,
        package("app", digest="old-digest"),
    )
    after = solved(
        LINUX,
        package("app", digest="new-digest"),
    )

    result = compare_target_results(before, after)

    change = result.package_changes[0]

    assert change.artifact_changed is True
    assert change.before_sha256 == "old-digest"
    assert change.after_sha256 == "new-digest"


def test_new_source_build_requirement_is_regression() -> None:
    before = solved(WINDOWS, package("app"))
    after = solved(LINUX, package("app", source_build=True))

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.REGRESSION
    assert result.source_build_introduced == ("app",)
    assert result.source_build_removed == ()


def test_removed_source_build_requirement_is_improvement() -> None:
    before = solved(WINDOWS, package("app", source_build=True))
    after = solved(LINUX, package("app"))

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.IMPROVEMENT
    assert result.source_build_removed == ("app",)


def test_new_and_removed_build_risks_produce_mixed_outcome() -> None:
    before = solved(
        WINDOWS,
        package("app"),
        package("alpha", source_build=True),
        package("beta"),
        edges=(
            ("app", "alpha"),
            ("app", "beta"),
        ),
    )

    after = solved(
        LINUX,
        package("app"),
        package("alpha"),
        package("beta", source_build=True),
        edges=(
            ("app", "alpha"),
            ("app", "beta"),
        ),
    )

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.MIXED
    assert result.source_build_introduced == ("beta",)
    assert result.source_build_removed == ("alpha",)


def test_new_transitive_sdist_is_a_source_build_regression() -> None:
    before = solved(WINDOWS, package("app"))

    after = solved(
        LINUX,
        package("app"),
        package("native-dep", source_build=True),
        edges=(("app", "native-dep"),),
    )

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.REGRESSION
    assert result.source_build_introduced == ("native-dep",)


def test_metadata_verification_change_is_reported() -> None:
    before = solved(
        WINDOWS,
        package("app", verified=False),
    )
    after = solved(
        LINUX,
        package("app", verified=True),
    )

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.CHANGED
    assert result.package_changes[0].metadata_verification_changed is True


def test_extras_change_is_reported() -> None:
    before = solved(
        WINDOWS,
        package("app", extras=("cli",)),
    )

    after = solved(
        LINUX,
        package("app", extras=("cli", "server")),
    )

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.CHANGED
    assert result.package_changes[0].extras_changed is True
    assert result.package_changes[0].after_extras == ("cli", "server")


def test_direct_root_becoming_transitive_is_reported() -> None:
    packages = (
        package("app"),
        package("shared"),
    )

    before = solved(
        WINDOWS,
        *packages,
        roots=("app", "shared"),
        edges=(("app", "shared"),),
    )

    after = solved(
        LINUX,
        *packages,
        roots=("app",),
        edges=(("app", "shared"),),
    )

    result = compare_target_results(before, after)

    shared = next(change for change in result.package_changes if change.name == "shared")

    assert shared.root_membership_changed is True
    assert shared.before_is_root is True
    assert shared.after_is_root is False


def test_shared_dependency_records_all_direct_parents() -> None:
    resolution = solved(
        WINDOWS,
        package("frontend"),
        package("backend"),
        package("shared"),
        package("leaf"),
        roots=("frontend", "backend"),
        edges=(
            ("frontend", "shared"),
            ("backend", "shared"),
            ("shared", "leaf"),
        ),
    )

    graph = build_dependency_graph(resolution)

    shared = graph.trace_for("shared")
    leaf = graph.trace_for("leaf")

    assert shared.parents == ("backend", "frontend")
    assert shared.example_path == ("backend", "shared")
    assert leaf.example_path == ("backend", "shared", "leaf")


def test_cyclic_dependencies_are_safe_to_traverse() -> None:
    resolution = solved(
        WINDOWS,
        package("app"),
        package("shared"),
        edges=(
            ("app", "shared"),
            ("shared", "app"),
        ),
    )

    graph = build_dependency_graph(resolution)

    assert graph.trace_for("app").example_path == ("app",)
    assert graph.trace_for("shared").example_path == (
        "app",
        "shared",
    )
    assert graph.trace_for("app").parents == ("shared",)


def test_graph_is_deterministic_across_edge_order() -> None:
    packages = (
        package("app"),
        package("alpha"),
        package("beta"),
    )

    first = solved(
        WINDOWS,
        *packages,
        edges=(("app", "beta"), ("app", "alpha")),
    )

    second = solved(
        WINDOWS,
        *packages,
        edges=(("app", "alpha"), ("app", "beta")),
    )

    assert build_dependency_graph(first) == build_dependency_graph(second)


def test_graph_rejects_unknown_edge_endpoint() -> None:
    resolution = solved(
        WINDOWS,
        package("app"),
        edges=(("app", "missing"),),
    )

    with pytest.raises(
        GraphConstructionError,
        match="unresolved package",
    ):
        build_dependency_graph(resolution)


def test_graph_rejects_unreachable_package() -> None:
    resolution = solved(
        WINDOWS,
        package("app"),
        package("orphan"),
    )

    with pytest.raises(
        GraphConstructionError,
        match="cannot be reached",
    ):
        build_dependency_graph(resolution)


def test_graph_rejects_missing_roots() -> None:
    resolution = solved(
        WINDOWS,
        package("app"),
        roots=(),
    )

    with pytest.raises(
        GraphConstructionError,
        match="no recorded root",
    ):
        build_dependency_graph(resolution)


def test_graph_rejects_unknown_root() -> None:
    resolution = solved(
        WINDOWS,
        package("app"),
        roots=("missing",),
    )

    with pytest.raises(
        GraphConstructionError,
        match="root packages are absent",
    ):
        build_dependency_graph(resolution)


def test_graph_rejects_duplicate_package_names() -> None:
    resolution = solved(
        WINDOWS,
        package("app"),
        package("app", "2.0"),
    )

    with pytest.raises(
        GraphConstructionError,
        match="duplicate package",
    ):
        build_dependency_graph(resolution)


def test_graph_rejects_incomplete_resolution() -> None:
    resolution = unsuccessful(
        WINDOWS,
        TargetResolutionStatus.INDETERMINATE,
    )

    with pytest.raises(
        GraphConstructionError,
        match="solved resolution",
    ):
        build_dependency_graph(resolution)


def test_empty_resolution_produces_empty_graph() -> None:
    resolution = solved(
        WINDOWS,
        roots=(),
    )

    graph = build_dependency_graph(resolution)

    assert graph.roots == ()
    assert graph.packages == ()
    assert graph.edges == ()
    assert graph.traces == ()


def test_solved_to_conflict_is_regression() -> None:
    before = solved(WINDOWS, package("app"))
    after = unsuccessful(
        LINUX,
        TargetResolutionStatus.CONFLICT,
    )

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.REGRESSION
    assert result.from_graph is None
    assert result.to_graph is None
    assert result.package_changes == ()
    assert result.notes


def test_conflict_to_solved_is_improvement() -> None:
    before = unsuccessful(
        WINDOWS,
        TargetResolutionStatus.CONFLICT,
    )
    after = solved(LINUX, package("app"))

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.IMPROVEMENT


def test_both_conflicting_targets_are_explicit() -> None:
    before = unsuccessful(
        WINDOWS,
        TargetResolutionStatus.CONFLICT,
    )
    after = unsuccessful(
        LINUX,
        TargetResolutionStatus.CONFLICT,
    )

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.BOTH_UNRESOLVABLE
    assert result.package_changes == ()


def test_unknown_metadata_does_not_produce_graph_diff() -> None:
    before = solved(WINDOWS, package("app"))
    after = unsuccessful(
        LINUX,
        TargetResolutionStatus.INDETERMINATE,
    )

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.INDETERMINATE
    assert result.from_graph is None
    assert result.package_changes == ()


def test_limit_reached_is_not_reported_as_conflict() -> None:
    before = solved(WINDOWS, package("app"))
    after = unsuccessful(
        LINUX,
        TargetResolutionStatus.LIMIT_REACHED,
    )

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.LIMIT_REACHED


def test_search_limit_takes_precedence_over_indeterminate() -> None:
    before = unsuccessful(
        WINDOWS,
        TargetResolutionStatus.LIMIT_REACHED,
    )
    after = unsuccessful(
        LINUX,
        TargetResolutionStatus.INDETERMINATE,
    )

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.LIMIT_REACHED


def test_truncated_success_keeps_a_visible_warning() -> None:
    before = solved(
        WINDOWS,
        package("app"),
        truncated=True,
    )
    after = solved(
        LINUX,
        package("app"),
    )

    result = compare_target_results(before, after)

    assert result.outcome is MigrationOutcome.UNCHANGED
    assert any("truncated" in note for note in result.notes)


def test_json_output_contains_graphs_and_scope() -> None:
    before = solved(WINDOWS, package("app"))
    after = solved(LINUX, package("app"))

    result = compare_target_results(before, after)
    payload = result.model_dump(mode="json")

    assert payload["outcome"] == "unchanged"
    assert payload["from_graph"]["roots"] == ["app"]
    assert "runtime" in payload["evidence_scope"]


class MemorySource:
    """Minimal async package source for an end-to-end test."""

    def __init__(self) -> None:
        self.projects: dict[str, list[DistributionFile]] = defaultdict(list)
        self.metadata: dict[str, DistributionMetadata] = {}

    def add(
        self,
        name: str,
        *,
        dependencies: tuple[str, ...] = (),
    ) -> None:
        version = "1.0"
        filename_name = canonicalize_name(name).replace("-", "_")
        filename = f"{filename_name}-{version}-py3-none-any.whl"

        artifact = DistributionFile(
            filename=filename,
            url=f"https://files.pythonhosted.org/{filename}",
            version=version,
            kind=DistributionKind.WHEEL,
            hashes={},
            metadata_available=True,
        )

        self.projects[name].append(artifact)

        self.metadata[filename] = DistributionMetadata(
            filename=filename,
            name=name,
            version=version,
            metadata_version="2.4",
            requires_dist=dependencies,
            dependencies_complete=True,
            hash_verified=True,
        )

    async def get_project(
        self,
        name: str,
    ) -> ProjectDistributions:
        files = tuple(self.projects.get(name, ()))

        return ProjectDistributions(
            name=name,
            api_version="1.4",
            versions=("1.0",) if files else (),
            files=files,
        )

    async def get_distribution_metadata(
        self,
        distribution: DistributionFile,
    ) -> DistributionMetadata | None:
        return self.metadata.get(distribution.filename)


@pytest.mark.asyncio
async def test_end_to_end_platform_specific_migration() -> None:
    source = MemorySource()

    source.add(
        "app",
        dependencies=(
            "common>=1",
            "colorama; sys_platform == 'win32'",
            "linux-helper; sys_platform == 'linux'",
        ),
    )
    source.add("common")
    source.add("colorama")
    source.add("linux-helper")

    result = await compare_resolved_targets(
        ["app"],
        WINDOWS,
        LINUX,
        source,
    )

    assert result.outcome is MigrationOutcome.CHANGED
    assert result.from_resolution.versions == {
        "app": "1.0",
        "colorama": "1.0",
        "common": "1.0",
    }
    assert result.to_resolution.versions == {
        "app": "1.0",
        "common": "1.0",
        "linux-helper": "1.0",
    }

    assert result.from_graph is not None
    assert result.to_graph is not None

    assert result.from_graph.trace_for("colorama").example_path == ("app", "colorama")

    assert result.to_graph.trace_for("linux-helper").example_path == ("app", "linux-helper")


@pytest.mark.asyncio
async def test_root_environment_marker_changes_applicability() -> None:
    source = MemorySource()
    source.add("app")

    result = await compare_resolved_targets(
        ['app; sys_platform == "win32"'],
        WINDOWS,
        LINUX,
        source,
    )

    assert result.outcome is MigrationOutcome.CHANGED
    assert result.from_resolution.roots == ("app",)
    assert result.to_resolution.roots == ()
    assert result.to_resolution.selected == ()

    assert result.package_changes[0].name == "app"
    assert result.package_changes[0].kind is ChangeKind.REMOVED


@pytest.mark.asyncio
async def test_end_to_end_unavailable_transitive_package() -> None:
    source = MemorySource()

    source.add(
        "app",
        dependencies=("missing-package>=1",),
    )

    result = await compare_resolved_targets(
        ["app"],
        WINDOWS,
        LINUX,
        source,
    )

    assert result.outcome is MigrationOutcome.BOTH_UNRESOLVABLE
    assert result.from_resolution.status is TargetResolutionStatus.CONFLICT
    assert result.to_resolution.status is TargetResolutionStatus.CONFLICT


@pytest.mark.asyncio
async def test_string_input_is_rejected_before_resolution() -> None:
    with pytest.raises(
        TargetResolutionInputError,
        match="collection",
    ):
        await compare_resolved_targets(
            "app",
            WINDOWS,
            LINUX,
            MemorySource(),
        )

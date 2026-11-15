from __future__ import annotations

import pytest

from compatag.resolver import (
    ConflictCause,
    IncompleteMetadataError,
    OfflineCandidate,
    OfflineRepository,
    OfflineResolutionStatus,
    OfflineResolverInputError,
    UnsupportedRequirementError,
    resolve_offline,
)


def candidate(
    name: str,
    version: str,
    *dependencies: str,
) -> OfflineCandidate:
    return OfflineCandidate(
        name=name,
        version=version,
        requires_dist=dependencies,
    )


def catalog(
    *candidates: OfflineCandidate,
) -> OfflineRepository:
    grouped: dict[str, list[OfflineCandidate]] = {}

    for item in candidates:
        grouped.setdefault(item.name, []).append(item)

    return OfflineRepository(grouped)


def test_simple_resolution() -> None:
    repository = catalog(
        candidate("app", "1.0", "shared>=2"),
        candidate("shared", "2.5"),
    )

    result = resolve_offline(["app"], repository)

    assert result.status is OfflineResolutionStatus.SOLVED
    assert result.versions == {
        "app": "1.0",
        "shared": "2.5",
    }
    assert result.edges == (("app", "shared"),)
    assert result.causes == ()


def test_latest_compatible_version_is_preferred() -> None:
    repository = catalog(
        candidate("demo", "1.0"),
        candidate("demo", "3.0"),
        candidate("demo", "2.0"),
    )

    result = resolve_offline(["demo<3"], repository)

    assert result.status is OfflineResolutionStatus.SOLVED
    assert result.versions == {"demo": "2.0"}


def test_exact_version_pin() -> None:
    repository = catalog(
        candidate("demo", "1.0"),
        candidate("demo", "2.0"),
    )

    result = resolve_offline(["demo==1.0"], repository)

    assert result.versions == {"demo": "1.0"}


def test_shared_dependency_constraints_are_combined() -> None:
    repository = catalog(
        candidate("app-a", "1.0", "shared>=2"),
        candidate("app-b", "1.0", "shared<3"),
        candidate("shared", "1.0"),
        candidate("shared", "2.5"),
        candidate("shared", "3.0"),
    )

    result = resolve_offline(
        ["app-a", "app-b"],
        repository,
    )

    assert result.status is OfflineResolutionStatus.SOLVED
    assert result.versions["shared"] == "2.5"
    assert ("app-a", "shared") in result.edges
    assert ("app-b", "shared") in result.edges


def test_conflicting_root_constraints() -> None:
    repository = catalog(
        candidate("shared", "2.0"),
        candidate("shared", "3.0"),
    )

    result = resolve_offline(
        ["shared>=3", "shared<3"],
        repository,
    )

    assert result.status is OfflineResolutionStatus.CONFLICT
    assert result.selected == ()
    assert result.edges == ()
    assert result.causes
    assert all(isinstance(cause, ConflictCause) for cause in result.causes)


def test_transitive_conflict() -> None:
    repository = catalog(
        candidate("app-a", "1.0", "shared>=3"),
        candidate("app-b", "1.0", "shared<3"),
        candidate("shared", "2.0"),
        candidate("shared", "3.0"),
    )

    result = resolve_offline(
        ["app-a", "app-b"],
        repository,
    )

    assert result.status is OfflineResolutionStatus.CONFLICT
    assert result.causes
    assert any("shared" in cause.requirement for cause in result.causes)


def test_backtracking_selects_older_parent_version() -> None:
    repository = catalog(
        candidate("app", "2.0", "shared>=3"),
        candidate("app", "1.0", "shared>=2,<3"),
        candidate("plugin", "1.0", "shared<3"),
        candidate("shared", "2.5"),
        candidate("shared", "3.5"),
    )

    result = resolve_offline(
        ["app", "plugin"],
        repository,
    )

    assert result.status is OfflineResolutionStatus.SOLVED
    assert result.versions == {
        "app": "1.0",
        "plugin": "1.0",
        "shared": "2.5",
    }


def test_backtracking_across_multiple_levels() -> None:
    repository = catalog(
        candidate("app", "2.0", "middle>=2"),
        candidate("app", "1.0", "middle<2"),
        candidate("middle", "2.0", "shared>=3"),
        candidate("middle", "1.0", "shared<3"),
        candidate("plugin", "1.0", "shared<3"),
        candidate("shared", "2.0"),
        candidate("shared", "3.0"),
    )

    result = resolve_offline(
        ["app", "plugin"],
        repository,
    )

    assert result.status is OfflineResolutionStatus.SOLVED
    assert result.versions == {
        "app": "1.0",
        "middle": "1.0",
        "plugin": "1.0",
        "shared": "2.0",
    }


def test_two_package_cycle_resolves() -> None:
    repository = catalog(
        candidate("alpha", "1.0", "beta==1.0"),
        candidate("beta", "1.0", "alpha==1.0"),
    )

    result = resolve_offline(["alpha"], repository)

    assert result.status is OfflineResolutionStatus.SOLVED
    assert result.versions == {
        "alpha": "1.0",
        "beta": "1.0",
    }
    assert ("alpha", "beta") in result.edges
    assert ("beta", "alpha") in result.edges


def test_self_dependency_does_not_loop_forever() -> None:
    repository = catalog(
        candidate("alpha", "1.0", "alpha>=1"),
    )

    result = resolve_offline(["alpha"], repository)

    assert result.status is OfflineResolutionStatus.SOLVED
    assert result.versions == {"alpha": "1.0"}


def test_unavailable_project_is_a_catalog_conflict() -> None:
    result = resolve_offline(
        ["missing-package>=1"],
        OfflineRepository({}),
    )

    assert result.status is OfflineResolutionStatus.CONFLICT
    assert result.causes
    assert any("missing-package" in cause.requirement for cause in result.causes)


def test_unsatisfied_version_constraint() -> None:
    repository = catalog(
        candidate("demo", "1.0"),
        candidate("demo", "2.0"),
    )

    result = resolve_offline(["demo>=3"], repository)

    assert result.status is OfflineResolutionStatus.CONFLICT


def test_unrelated_candidates_are_not_selected() -> None:
    repository = catalog(
        candidate("app", "1.0"),
        candidate("unused", "9.0"),
    )

    result = resolve_offline(["app"], repository)

    assert result.versions == {"app": "1.0"}


def test_empty_roots_return_empty_solution() -> None:
    result = resolve_offline(
        [],
        OfflineRepository({}),
    )

    assert result.status is OfflineResolutionStatus.SOLVED
    assert result.selected == ()
    assert result.edges == ()
    assert result.rounds == 0


def test_round_limit_is_not_reported_as_conflict() -> None:
    repository = catalog(
        candidate("app", "1.0", "middle"),
        candidate("middle", "1.0", "leaf"),
        candidate("leaf", "1.0"),
    )

    result = resolve_offline(
        ["app"],
        repository,
        max_rounds=1,
    )

    assert result.status is OfflineResolutionStatus.LIMIT_REACHED
    assert result.causes == ()
    assert result.selected == ()


@pytest.mark.parametrize(
    "rounds",
    [0, -1, 1001, True],
)
def test_invalid_round_limit(rounds: int) -> None:
    with pytest.raises(
        OfflineResolverInputError,
        match="max_rounds",
    ):
        resolve_offline(
            ["demo"],
            OfflineRepository({}),
            max_rounds=rounds,
        )


def test_string_is_not_accepted_as_roots_collection() -> None:
    with pytest.raises(
        OfflineResolverInputError,
        match="iterable",
    ):
        resolve_offline(
            "demo",
            OfflineRepository({}),
        )


def test_invalid_root_requirement() -> None:
    with pytest.raises(
        OfflineResolverInputError,
        match="invalid requirement",
    ):
        resolve_offline(
            ["not a valid requirement !"],
            OfflineRepository({}),
        )


@pytest.mark.parametrize(
    "requirement",
    [
        "demo[cli]",
        "demo; sys_platform == 'win32'",
        "demo @ https://example.com/demo.whl",
    ],
)
def test_unsupported_root_features_are_rejected(
    requirement: str,
) -> None:
    with pytest.raises(UnsupportedRequirementError):
        resolve_offline(
            [requirement],
            OfflineRepository({}),
        )


@pytest.mark.parametrize(
    "requirement",
    [
        "rich; extra == 'cli'",
        "colorama; sys_platform == 'win32'",
        "other[feature]>=1",
    ],
)
def test_unsupported_transitive_features_are_rejected(
    requirement: str,
) -> None:
    with pytest.raises(UnsupportedRequirementError):
        candidate(
            "demo",
            "1.0",
            requirement,
        )


def test_incomplete_dependency_metadata_is_rejected() -> None:
    with pytest.raises(
        IncompleteMetadataError,
        match="incomplete",
    ):
        OfflineCandidate(
            name="demo",
            version="1.0",
            dependencies_complete=False,
        )


def test_invalid_candidate_version() -> None:
    with pytest.raises(
        OfflineResolverInputError,
        match="invalid version",
    ):
        candidate(
            "demo",
            "not-a-version",
        )


def test_invalid_candidate_name() -> None:
    with pytest.raises(
        OfflineResolverInputError,
        match="invalid Python package name",
    ):
        candidate(
            "bad name!",
            "1.0",
        )


def test_repository_rejects_mismatched_project_name() -> None:
    with pytest.raises(
        OfflineResolverInputError,
        match="does not belong",
    ):
        OfflineRepository(
            {
                "alpha": (candidate("beta", "1.0"),),
            }
        )


def test_repository_rejects_duplicate_versions() -> None:
    with pytest.raises(
        OfflineResolverInputError,
        match="duplicate candidate version",
    ):
        OfflineRepository(
            {
                "demo": (
                    candidate("demo", "1.0"),
                    candidate("demo", "1.0.0"),
                ),
            }
        )


def test_repository_rejects_normalized_name_collisions() -> None:
    with pytest.raises(
        OfflineResolverInputError,
        match="duplicate project",
    ):
        OfflineRepository(
            {
                "Demo_Package": (candidate("demo-package", "1.0"),),
                "demo.package": (candidate("demo-package", "2.0"),),
            }
        )


def test_package_names_are_normalized() -> None:
    repository = catalog(
        candidate("Demo_Package", "1.0"),
    )

    result = resolve_offline(
        ["demo.package>=1"],
        repository,
    )

    assert result.status is OfflineResolutionStatus.SOLVED
    assert result.versions == {"demo-package": "1.0"}


def test_result_is_deterministic_across_catalog_order() -> None:
    first = catalog(
        candidate("app", "1.0", "shared"),
        candidate("shared", "2.0"),
        candidate("shared", "1.0"),
    )

    second = catalog(
        candidate("shared", "1.0"),
        candidate("shared", "2.0"),
        candidate("app", "1.0", "shared"),
    )

    a = resolve_offline(["app"], first)
    b = resolve_offline(["app"], second)

    assert a.status is b.status
    assert a.selected == b.selected
    assert a.edges == b.edges


def test_resolutions_are_independent() -> None:
    repository = catalog(
        candidate("app", "1.0", "shared<2"),
        candidate("shared", "1.0"),
        candidate("shared", "2.0"),
    )

    first = resolve_offline(["app"], repository)
    second = resolve_offline(["shared>=2"], repository)

    assert first.versions["shared"] == "1.0"
    assert second.versions["shared"] == "2.0"


def test_conflict_causes_identify_dependent_packages() -> None:
    repository = catalog(
        candidate("parent-a", "1.0", "shared>=3"),
        candidate("parent-b", "1.0", "shared<3"),
        candidate("shared", "2.0"),
        candidate("shared", "3.0"),
    )

    result = resolve_offline(
        ["parent-a", "parent-b"],
        repository,
    )

    assert result.status is OfflineResolutionStatus.CONFLICT
    assert any(cause.required_by is not None for cause in result.causes)

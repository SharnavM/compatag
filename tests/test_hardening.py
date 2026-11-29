from __future__ import annotations

from collections import defaultdict

import pytest

from compatag.distributions import (
    DistributionFile,
    DistributionKind,
    ProjectDistributions,
)
from compatag.metadata import (
    DistributionMetadata,
    MetadataParseError,
    parse_distribution_metadata,
)
from compatag.target_resolver import (
    ResolutionLimits,
    TargetResolutionStatus,
    resolve_target,
)
from compatag.targets import TargetEnvironment

TARGET = TargetEnvironment(
    python_version="3.11",
    platform="win_amd64",
)


def make_wheel(
    name: str,
    version: str,
    *,
    available: bool = True,
) -> DistributionFile:
    filename = f"{name}-{version}-py3-none-any.whl"

    return DistributionFile(
        filename=filename,
        url=f"https://files.pythonhosted.org/{filename}",
        version=version,
        kind=DistributionKind.WHEEL,
        hashes={},
        metadata_available=available,
    )


class MemorySource:
    def __init__(self) -> None:
        self.files: dict[str, list[DistributionFile]] = defaultdict(list)
        self.metadata: dict[str, DistributionMetadata] = {}

        self.project_requests = 0
        self.metadata_requests = 0

    def add(
        self,
        name: str,
        version: str,
        *,
        dependencies: tuple[str, ...] = (),
        metadata_available: bool = True,
    ) -> None:
        artifact = make_wheel(
            name,
            version,
            available=metadata_available,
        )

        self.files[name].append(artifact)

        if metadata_available:
            self.metadata[artifact.filename] = DistributionMetadata(
                filename=artifact.filename,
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
        self.project_requests += 1
        files = tuple(self.files.get(name, ()))

        return ProjectDistributions(
            name=name,
            api_version="1.4",
            versions=tuple(sorted({file.version for file in files if file.version is not None})),
            files=files,
        )

    async def get_distribution_metadata(
        self,
        distribution: DistributionFile,
    ) -> DistributionMetadata | None:
        self.metadata_requests += 1
        return self.metadata.get(distribution.filename)


def test_valid_dependency_metadata_is_parsed() -> None:
    contents = (
        b"Metadata-Version: 2.4\n"
        b"Name: demo\n"
        b"Version: 1.0\n"
        b"Requires-Python: >=3.11\n"
        b"Requires-Dist: shared>=2\n"
        b"Requires-Dist: rich; extra == 'cli'\n"
        b"Provides-Extra: cli\n"
        b"\n"
    )

    result = parse_distribution_metadata(
        contents,
        make_wheel("demo", "1.0"),
    )

    assert result.name == "demo"
    assert result.version == "1.0"
    assert result.requires_python == ">=3.11"
    assert len(result.requires_dist) == 2
    assert result.provides_extra == ("cli",)
    assert result.dependencies_complete is True


def test_unrelated_invalid_license_does_not_hide_valid_dependencies() -> None:
    contents = (
        b"Metadata-Version: 2.4\n"
        b"Name: demo\n"
        b"Version: 1.0\n"
        b"License-Expression: NOT A VALID SPDX LICENSE\n"
        b"Requires-Dist: shared>=2\n"
        b"\n"
    )

    result = parse_distribution_metadata(
        contents,
        make_wheel("demo", "1.0"),
    )

    assert result.requires_dist == ("shared>=2",)
    assert result.dependencies_complete is True


def test_malformed_dependency_is_rejected() -> None:
    contents = (
        b"Metadata-Version: 2.4\nName: demo\nVersion: 1.0\nRequires-Dist: ?invalid-dependency\n\n"
    )

    with pytest.raises(MetadataParseError):
        parse_distribution_metadata(
            contents,
            make_wheel("demo", "1.0"),
        )


def test_repeated_name_header_is_rejected() -> None:
    contents = b"Metadata-Version: 2.4\nName: demo\nName: another\nVersion: 1.0\n\n"

    with pytest.raises(MetadataParseError):
        parse_distribution_metadata(
            contents,
            make_wheel("demo", "1.0"),
        )


def test_metadata_version_mismatch_is_rejected() -> None:
    contents = b"Metadata-Version: 2.4\nName: demo\nVersion: 2.0\n\n"

    with pytest.raises(
        MetadataParseError,
        match="does not match",
    ):
        parse_distribution_metadata(
            contents,
            make_wheel("demo", "1.0"),
        )


def test_missing_required_metadata_is_rejected() -> None:
    contents = b"Summary: This is not sufficient Core Metadata\n\n"

    with pytest.raises(MetadataParseError):
        parse_distribution_metadata(
            contents,
            make_wheel("demo", "1.0"),
        )


def test_wheel_with_no_declared_dependencies_is_complete() -> None:
    contents = b"Metadata-Version: 2.4\nName: demo\nVersion: 1.0\n\n"

    result = parse_distribution_metadata(
        contents,
        make_wheel("demo", "1.0"),
    )

    assert result.requires_dist == ()
    assert result.dependencies_complete is True


@pytest.mark.asyncio
async def test_latest_candidate_is_fetched_lazily() -> None:
    source = MemorySource()

    for version in range(1, 81):
        source.add("demo", f"{version}.0")

    result = await resolve_target(
        ["demo"],
        TARGET,
        source,
    )

    assert result.status is TargetResolutionStatus.SOLVED
    assert result.versions == {"demo": "80.0"}

    assert source.project_requests == 1
    assert source.metadata_requests == 1
    assert result.metadata_requests == 1
    assert result.search_truncated is False


@pytest.mark.asyncio
async def test_exact_pin_avoids_unrelated_historical_metadata() -> None:
    source = MemorySource()

    for version in range(1, 81):
        source.add("demo", f"{version}.0")

    result = await resolve_target(
        ["demo==10.0"],
        TARGET,
        source,
    )

    assert result.status is TargetResolutionStatus.SOLVED
    assert result.versions == {"demo": "10.0"}
    assert source.metadata_requests == 1


@pytest.mark.asyncio
async def test_backtracking_fetches_older_candidate_when_needed() -> None:
    source = MemorySource()

    source.add(
        "demo",
        "2.0",
        dependencies=("missing-package>=1",),
    )
    source.add("demo", "1.0")

    result = await resolve_target(
        ["demo"],
        TARGET,
        source,
    )

    assert result.status is TargetResolutionStatus.SOLVED
    assert result.versions == {"demo": "1.0"}
    assert source.metadata_requests == 2


@pytest.mark.asyncio
async def test_candidate_limit_is_not_a_false_conflict() -> None:
    source = MemorySource()

    source.add(
        "demo",
        "2.0",
        dependencies=("missing-package>=1",),
    )
    source.add("demo", "1.0")

    result = await resolve_target(
        ["demo"],
        TARGET,
        source,
        limits=ResolutionLimits(
            max_versions_per_project=1,
        ),
    )

    assert result.status is TargetResolutionStatus.LIMIT_REACHED
    assert result.search_truncated is True
    assert result.selected == ()


@pytest.mark.asyncio
async def test_missing_newer_metadata_does_not_hide_older_solution() -> None:
    source = MemorySource()

    source.add(
        "demo",
        "3.0",
        metadata_available=False,
    )
    source.add("demo", "2.0")

    result = await resolve_target(
        ["demo"],
        TARGET,
        source,
    )

    assert result.status is TargetResolutionStatus.SOLVED
    assert result.versions == {"demo": "2.0"}
    assert result.notes
    assert source.metadata_requests == 1


@pytest.mark.asyncio
async def test_metadata_budget_still_applies_to_lazy_search() -> None:
    source = MemorySource()

    source.add(
        "demo",
        "3.0",
        dependencies=("missing-package>=1",),
    )
    source.add("demo", "2.0")

    result = await resolve_target(
        ["demo"],
        TARGET,
        source,
        limits=ResolutionLimits(
            max_metadata_requests=1,
        ),
    )

    assert result.status is TargetResolutionStatus.LIMIT_REACHED
    assert result.selected == ()


@pytest.mark.asyncio
async def test_resolution_is_independent_for_each_target() -> None:
    source = MemorySource()

    source.add(
        "demo",
        "2.0",
        dependencies=("shared>=1",),
    )
    source.add("shared", "1.0")

    windows = await resolve_target(
        ["demo"],
        TARGET,
        source,
    )

    linux = await resolve_target(
        ["demo"],
        TargetEnvironment(
            python_version="3.11",
            platform="manylinux_2_17_aarch64",
        ),
        source,
    )

    assert windows.status is TargetResolutionStatus.SOLVED
    assert linux.status is TargetResolutionStatus.SOLVED
    assert windows.versions == linux.versions
    assert windows.edges == linux.edges

from __future__ import annotations

import asyncio
import hashlib
from collections import defaultdict

import httpx
import pytest
from packaging.utils import canonicalize_name

from compatag.distributions import (
    DistributionFile,
    DistributionKind,
    ProjectDistributions,
)
from compatag.metadata import DistributionMetadata
from compatag.pypi import PyPIClient
from compatag.target_resolver import (
    ResolutionLimits,
    TargetResolutionInputError,
    TargetResolutionStatus,
    resolve_target,
)
from compatag.targets import TargetEnvironment

LINUX = TargetEnvironment(
    python_version="3.11",
    platform="manylinux_2_17_aarch64",
)

WINDOWS = TargetEnvironment(
    python_version="3.11",
    platform="win_amd64",
)


def wheel_filename(
    name: str,
    version: str,
    platform: str = "any",
) -> str:
    distribution_name = str(canonicalize_name(name)).replace("-", "_")

    if platform == "any":
        return f"{distribution_name}-{version}-py3-none-any.whl"

    return f"{distribution_name}-{version}-cp311-cp311-{platform}.whl"


class MemorySource:
    def __init__(self) -> None:
        self.files: dict[str, list[DistributionFile]] = defaultdict(list)
        self.metadata: dict[str, DistributionMetadata | None] = {}
        self.project_requests = 0
        self.metadata_requests = 0

    def add(
        self,
        name: str,
        version: str,
        *,
        dependencies: tuple[str, ...] = (),
        extras: tuple[str, ...] = (),
        platform: str = "any",
        kind: DistributionKind = DistributionKind.WHEEL,
        metadata_available: bool = True,
        dependencies_complete: bool = True,
        requires_python: str | None = None,
        yanked: bool = False,
    ) -> DistributionFile:
        filename = (
            wheel_filename(name, version, platform)
            if kind is DistributionKind.WHEEL
            else f"{name}-{version}.tar.gz"
        )

        artifact = DistributionFile(
            filename=filename,
            url=f"https://files.pythonhosted.org/{filename}",
            version=version,
            kind=kind,
            hashes={},
            metadata_available=metadata_available,
            requires_python=requires_python,
            yanked=yanked,
        )

        self.files[name].append(artifact)

        self.metadata[filename] = (
            DistributionMetadata(
                filename=filename,
                name=name,
                version=version,
                metadata_version="2.4",
                requires_python=requires_python,
                requires_dist=dependencies,
                provides_extra=extras,
                dependencies_complete=dependencies_complete,
                hash_verified=True,
            )
            if metadata_available
            else None
        )

        return artifact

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


@pytest.mark.asyncio
async def test_simple_transitive_resolution() -> None:
    source = MemorySource()
    source.add("app", "1.0", dependencies=("shared>=2",))
    source.add("shared", "2.5")

    result = await resolve_target(["app"], LINUX, source)

    assert result.status is TargetResolutionStatus.SOLVED
    assert result.versions == {"app": "1.0", "shared": "2.5"}
    assert result.edges == (("app", "shared"),)
    assert result.metadata_requests == 2


@pytest.mark.asyncio
async def test_backtracking_to_older_parent() -> None:
    source = MemorySource()
    source.add("app", "2.0", dependencies=("shared>=3",))
    source.add("app", "1.0", dependencies=("shared>=2,<3",))
    source.add("plugin", "1.0", dependencies=("shared<3",))
    source.add("shared", "2.5")
    source.add("shared", "3.5")

    result = await resolve_target(
        ["app", "plugin"],
        LINUX,
        source,
    )

    assert result.status is TargetResolutionStatus.SOLVED
    assert result.versions == {
        "app": "1.0",
        "plugin": "1.0",
        "shared": "2.5",
    }


@pytest.mark.asyncio
async def test_conflicting_dependency_constraints() -> None:
    source = MemorySource()
    source.add("parent-a", "1.0", dependencies=("shared>=3",))
    source.add("parent-b", "1.0", dependencies=("shared<3",))
    source.add("shared", "2.0")
    source.add("shared", "3.0")

    result = await resolve_target(
        ["parent-a", "parent-b"],
        LINUX,
        source,
    )

    assert result.status is TargetResolutionStatus.CONFLICT
    assert result.causes
    assert not result.selected


@pytest.mark.asyncio
async def test_platform_specific_dependencies() -> None:
    source = MemorySource()

    source.add(
        "app",
        "1.0",
        dependencies=(
            "common>=1",
            "colorama>=0.4; sys_platform == 'win32'",
        ),
    )
    source.add("common", "1.0")
    source.add("colorama", "0.4.6")

    linux = await resolve_target(["app"], LINUX, source)
    windows = await resolve_target(["app"], WINDOWS, source)

    assert linux.status is TargetResolutionStatus.SOLVED
    assert windows.status is TargetResolutionStatus.SOLVED

    assert "colorama" not in linux.versions
    assert windows.versions["colorama"] == "0.4.6"


@pytest.mark.asyncio
async def test_requested_extra_adds_dependencies() -> None:
    source = MemorySource()

    source.add(
        "app",
        "1.0",
        dependencies=(
            "base>=1",
            "rich>=13; extra == 'cli'",
        ),
        extras=("cli",),
    )
    source.add("base", "1.0")
    source.add("rich", "13.0")

    plain = await resolve_target(["app"], LINUX, source)
    with_extra = await resolve_target(["app[cli]"], LINUX, source)

    assert plain.status is TargetResolutionStatus.SOLVED
    assert with_extra.status is TargetResolutionStatus.SOLVED

    assert "rich" not in plain.versions
    assert with_extra.versions["rich"] == "13.0"

    app = next(package for package in with_extra.selected if package.name == "app")

    assert app.extras == ("cli",)


@pytest.mark.asyncio
async def test_multiple_extras_share_one_base_version() -> None:
    source = MemorySource()

    source.add(
        "app",
        "1.0",
        dependencies=(
            "first>=1; extra == 'one'",
            "second>=1; extra == 'two'",
        ),
        extras=("one", "two"),
    )
    source.add("first", "1.0")
    source.add("second", "1.0")

    result = await resolve_target(
        ["app[one,two]"],
        LINUX,
        source,
    )

    assert result.status is TargetResolutionStatus.SOLVED
    assert result.versions == {
        "app": "1.0",
        "first": "1.0",
        "second": "1.0",
    }

    app = next(package for package in result.selected if package.name == "app")
    assert app.extras == ("one", "two")


@pytest.mark.asyncio
async def test_unknown_extra_is_not_claimed_as_resolved() -> None:
    source = MemorySource()
    source.add("app", "1.0")

    result = await resolve_target(["app[missing]"], LINUX, source)

    assert result.status is TargetResolutionStatus.CONFLICT


@pytest.mark.asyncio
async def test_linux_wheel_is_selected_for_linux() -> None:
    source = MemorySource()

    source.add(
        "app",
        "1.0",
        platform="win_amd64",
        dependencies=("win-only",),
    )
    source.add(
        "app",
        "1.0",
        platform="manylinux_2_17_aarch64",
        dependencies=("linux-only",),
    )
    source.add("win-only", "1.0")
    source.add("linux-only", "1.0")

    result = await resolve_target(["app"], LINUX, source)

    assert result.status is TargetResolutionStatus.SOLVED
    assert "linux-only" in result.versions
    assert "win-only" not in result.versions

    app = next(package for package in result.selected if package.name == "app")
    assert "aarch64" in app.artifact.filename


@pytest.mark.asyncio
async def test_incompatible_wheel_without_sdist_conflicts() -> None:
    source = MemorySource()
    source.add(
        "app",
        "1.0",
        platform="win_amd64",
    )

    result = await resolve_target(["app"], LINUX, source)

    assert result.status is TargetResolutionStatus.CONFLICT


@pytest.mark.asyncio
async def test_requires_python_selects_older_release() -> None:
    source = MemorySource()

    source.add(
        "app",
        "2.0",
        requires_python=">=3.12",
    )
    source.add(
        "app",
        "1.0",
        requires_python=">=3.10",
    )

    result = await resolve_target(["app"], LINUX, source)

    assert result.status is TargetResolutionStatus.SOLVED
    assert result.versions == {"app": "1.0"}


@pytest.mark.asyncio
async def test_static_sdist_metadata_reports_build_risk() -> None:
    source = MemorySource()
    source.add(
        "app",
        "1.0",
        kind=DistributionKind.SDIST,
    )

    result = await resolve_target(["app"], LINUX, source)

    assert result.status is TargetResolutionStatus.SOLVED
    assert result.selected[0].source_build_required is True


@pytest.mark.asyncio
async def test_incomplete_sdist_metadata_is_indeterminate() -> None:
    source = MemorySource()
    source.add(
        "app",
        "1.0",
        kind=DistributionKind.SDIST,
        dependencies_complete=False,
    )

    result = await resolve_target(["app"], LINUX, source)

    assert result.status is TargetResolutionStatus.INDETERMINATE
    assert not result.selected


@pytest.mark.asyncio
async def test_missing_artifact_metadata_is_indeterminate() -> None:
    source = MemorySource()
    source.add(
        "app",
        "1.0",
        metadata_available=False,
    )

    result = await resolve_target(["app"], LINUX, source)

    assert result.status is TargetResolutionStatus.INDETERMINATE
    assert not result.selected


@pytest.mark.asyncio
async def test_uncertain_python_full_version_marker() -> None:
    source = MemorySource()
    source.add(
        "app",
        "1.0",
        dependencies=('dep; python_full_version >= "3.11.3"',),
    )

    result = await resolve_target(["app"], LINUX, source)

    assert result.status is TargetResolutionStatus.INDETERMINATE
    assert any("python_full_version" in note for note in result.notes)


@pytest.mark.asyncio
async def test_yanked_release_requires_exact_pin() -> None:
    source = MemorySource()
    source.add("app", "1.0", yanked=True)

    unpinned = await resolve_target(["app"], LINUX, source)
    pinned = await resolve_target(["app==1.0"], LINUX, source)

    assert unpinned.status is TargetResolutionStatus.CONFLICT
    assert pinned.status is TargetResolutionStatus.SOLVED


@pytest.mark.asyncio
async def test_project_limit_is_not_reported_as_conflict() -> None:
    source = MemorySource()
    source.add("app", "1.0", dependencies=("dep",))
    source.add("dep", "1.0")

    result = await resolve_target(
        ["app"],
        LINUX,
        source,
        limits=ResolutionLimits(max_projects=1),
    )

    assert result.status is TargetResolutionStatus.LIMIT_REACHED


@pytest.mark.asyncio
async def test_metadata_request_limit_is_enforced() -> None:
    source = MemorySource()
    source.add("app", "1.0", dependencies=("dep",))
    source.add("dep", "1.0")

    result = await resolve_target(
        ["app"],
        LINUX,
        source,
        limits=ResolutionLimits(max_metadata_requests=1),
    )

    assert result.status is TargetResolutionStatus.LIMIT_REACHED


@pytest.mark.asyncio
async def test_version_search_limit_is_not_false_conflict() -> None:
    source = MemorySource()

    for version in ("1.0", "2.0", "3.0"):
        source.add("app", version, dependencies=("missing",))

    result = await resolve_target(
        ["app"],
        LINUX,
        source,
        limits=ResolutionLimits(max_versions_per_project=1),
    )

    assert result.status is TargetResolutionStatus.LIMIT_REACHED


@pytest.mark.asyncio
async def test_empty_root_requirements_do_not_query_pypi() -> None:
    source = MemorySource()

    result = await resolve_target([], LINUX, source)

    assert result.status is TargetResolutionStatus.SOLVED
    assert result.selected == ()
    assert source.project_requests == 0


@pytest.mark.asyncio
async def test_inapplicable_root_marker_skips_requirement() -> None:
    source = MemorySource()

    result = await resolve_target(
        ['app; sys_platform == "win32"'],
        LINUX,
        source,
    )

    assert result.status is TargetResolutionStatus.SOLVED
    assert source.project_requests == 0


@pytest.mark.asyncio
async def test_direct_url_requirement_is_indeterminate() -> None:
    source = MemorySource()

    result = await resolve_target(
        ["app @ https://example.com/app.whl"],
        LINUX,
        source,
    )

    assert result.status is TargetResolutionStatus.INDETERMINATE
    assert source.project_requests == 0


@pytest.mark.asyncio
async def test_invalid_requirement_is_rejected() -> None:
    with pytest.raises(TargetResolutionInputError):
        await resolve_target(
            ["not a valid requirement !!!"],
            LINUX,
            MemorySource(),
        )


@pytest.mark.asyncio
async def test_string_roots_are_rejected() -> None:
    with pytest.raises(TargetResolutionInputError):
        await resolve_target("app", LINUX, MemorySource())


@pytest.mark.asyncio
async def test_same_source_can_resolve_different_targets() -> None:
    source = MemorySource()

    source.add(
        "app",
        "1.0",
        dependencies=(
            'windows-helper; sys_platform == "win32"',
            'linux-helper; sys_platform == "linux"',
        ),
    )
    source.add("windows-helper", "1.0")
    source.add("linux-helper", "1.0")

    linux = await resolve_target(["app"], LINUX, source)
    windows = await resolve_target(["app"], WINDOWS, source)

    assert linux.versions == {
        "app": "1.0",
        "linux-helper": "1.0",
    }
    assert windows.versions == {
        "app": "1.0",
        "windows-helper": "1.0",
    }


@pytest.mark.asyncio
async def test_resolver_does_not_block_event_loop() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowSource(MemorySource):
        async def get_project(
            self,
            name: str,
        ) -> ProjectDistributions:
            started.set()
            await release.wait()
            return await super().get_project(name)

    source = SlowSource()
    source.add("app", "1.0")

    task = asyncio.create_task(resolve_target(["app"], LINUX, source))

    await asyncio.wait_for(started.wait(), timeout=2.0)

    # The main event loop must remain responsive while the worker waits.
    completed = False

    async def tick() -> None:
        nonlocal completed
        await asyncio.sleep(0)
        completed = True

    await asyncio.wait_for(tick(), timeout=1.0)
    assert completed is True

    release.set()
    result = await asyncio.wait_for(task, timeout=3.0)

    assert result.status is TargetResolutionStatus.SOLVED


@pytest.mark.asyncio
async def test_cancellation_stops_worker() -> None:
    started = asyncio.Event()

    class SlowSource(MemorySource):
        async def get_project(
            self,
            name: str,
        ) -> ProjectDistributions:
            started.set()
            await asyncio.Event().wait()
            return await super().get_project(name)

    source = SlowSource()
    source.add("app", "1.0")

    task = asyncio.create_task(resolve_target(["app"], LINUX, source))

    await asyncio.wait_for(started.wait(), timeout=2.0)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=3.0)


@pytest.mark.asyncio
async def test_real_pypi_client_interface_with_mock_network() -> None:
    filename = wheel_filename("demo", "1.0")
    artifact_url = f"https://files.pythonhosted.org/{filename}"

    metadata_bytes = b"Metadata-Version: 2.4\nName: demo\nVersion: 1.0\nRequires-Python: >=3.11\n\n"

    digest = hashlib.sha256(metadata_bytes).hexdigest()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))

        if request.url.path == "/simple/demo/":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/vnd.pypi.simple.v1+json"},
                json={
                    "name": "demo",
                    "meta": {"api-version": "1.4"},
                    "versions": ["1.0"],
                    "files": [
                        {
                            "filename": filename,
                            "url": artifact_url,
                            "hashes": {"sha256": "artifact-hash"},
                            "core-metadata": {"sha256": digest},
                            "requires-python": ">=3.11",
                        }
                    ],
                },
            )

        if str(request.url) == f"{artifact_url}.metadata":
            return httpx.Response(200, content=metadata_bytes)

        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            result = await resolve_target(
                ["demo==1.0"],
                LINUX,
                client,
            )

    assert result.status is TargetResolutionStatus.SOLVED
    assert result.versions == {"demo": "1.0"}
    assert result.selected[0].metadata_hash_verified is True
    assert seen == [
        "https://pypi.org/simple/demo/",
        f"{artifact_url}.metadata",
    ]

from __future__ import annotations

import asyncio
import io
import time
import token
import tokenize
from collections import defaultdict
from collections.abc import Callable, Coroutine, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from enum import StrEnum
from threading import Event
from typing import Any, Protocol, TypeVar

from packaging.markers import (
    Marker,
    UndefinedComparison,
    UndefinedEnvironmentName,
)
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import (
    InvalidWheelFilename,
    canonicalize_name,
    parse_wheel_filename,
)
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict
from resolvelib import (
    AbstractProvider,
    BaseReporter,
    ResolutionImpossible,
    ResolutionTooDeep,
    Resolver,
)
from resolvelib.structs import RequirementInformation

from compatag.distributions import (
    DistributionFile,
    DistributionKind,
    ProjectDistributions,
)
from compatag.metadata import DistributionMetadata
from compatag.pypi import ProjectNotFoundError, PyPIError
from compatag.python_compat import (
    PythonSupport,
    evaluate_requires_python,
)
from compatag.targets import TargetEnvironment, compatibility_tags

T = TypeVar("T")


class DistributionMetadataSource(Protocol):
    async def get_project(self, name: str) -> ProjectDistributions: ...

    async def get_distribution_metadata(
        self,
        distribution: DistributionFile,
    ) -> DistributionMetadata | None: ...


class TargetResolutionStatus(StrEnum):
    SOLVED = "solved"
    CONFLICT = "conflict"
    INDETERMINATE = "indeterminate"
    LIMIT_REACHED = "limit_reached"


class TargetResolutionInputError(ValueError):
    """The requested resolution workload is invalid."""


class _ResolutionLimit(RuntimeError):
    pass


class _UncertainMetadata(RuntimeError):
    pass


class ResolvedPackage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    version: str
    artifact: DistributionFile
    extras: tuple[str, ...] = ()
    source_build_required: bool = False
    metadata_hash_verified: bool = False


class TargetResolutionResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: TargetResolutionStatus
    target: TargetEnvironment
    selected: tuple[ResolvedPackage, ...] = ()
    roots: tuple[str, ...] = ()
    search_truncated: bool = False
    edges: tuple[tuple[str, str], ...] = ()
    causes: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    rounds: int = 0
    projects_examined: int = 0
    metadata_requests: int = 0

    @property
    def versions(self) -> dict[str, str]:
        return {package.name: package.version for package in self.selected}


@dataclass(frozen=True)
class ResolutionLimits:
    max_rounds: int = 100
    max_projects: int = 64
    max_versions_per_project: int = 40
    max_metadata_requests: int = 256
    max_seconds: float = 90.0

    def __post_init__(self) -> None:
        for name in (
            "max_rounds",
            "max_projects",
            "max_versions_per_project",
            "max_metadata_requests",
        ):
            value = getattr(self, name)

            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise TargetResolutionInputError(f"{name} must be a positive integer")

        if not 0 < self.max_seconds <= 300:
            raise TargetResolutionInputError("max_seconds must be between 0 and 300")


@dataclass(frozen=True)
class _Requirement:
    name: str
    specifier: SpecifierSet
    extra: str | None
    display: str

    @property
    def identifier(self) -> str:
        return f"{self.name}[{self.extra}]" if self.extra is not None else self.name


@dataclass(frozen=True, eq=False)
class _Candidate:
    name: str
    version: Version
    artifact: DistributionFile
    metadata: DistributionMetadata
    extra: str | None
    dependencies: tuple[_Requirement, ...]

    @property
    def identifier(self) -> str:
        return f"{self.name}[{self.extra}]" if self.extra is not None else self.name


_UNKNOWN_MARKERS = frozenset(
    {
        "implementation_version",
        "python_full_version",
        "platform_release",
        "platform_version",
        "extras",
        "dependency_groups",
    }
)

_MARKER_VARIABLES = _UNKNOWN_MARKERS | frozenset(
    {
        "implementation_name",
        "os_name",
        "platform_machine",
        "platform_python_implementation",
        "platform_system",
        "python_version",
        "sys_platform",
        "extra",
    }
)


def _marker_variables(marker: Marker) -> set[str]:
    stream = io.StringIO(str(marker)).readline

    return {
        item.string
        for item in tokenize.generate_tokens(stream)
        if item.type == token.NAME and item.string in _MARKER_VARIABLES
    }


def _platform_machine(platform: str) -> str:
    if platform == "win_amd64":
        return "AMD64"
    if platform == "win_arm64":
        return "ARM64"
    if platform == "win32":
        return "x86"

    for architecture in (
        "loongarch64",
        "aarch64",
        "ppc64le",
        "ppc64",
        "s390x",
        "riscv64",
        "armv7l",
        "x86_64",
        "i686",
        "arm64",
    ):
        if platform.endswith(f"_{architecture}"):
            return architecture

    raise _UncertainMetadata(f"unknown target architecture: {platform}")


def _marker_environment(
    target: TargetEnvironment,
    extra: str,
) -> dict[str, str]:
    platform = target.platform

    if platform.startswith("win"):
        os_name, system, sys_platform = "nt", "Windows", "win32"
    elif platform.startswith("macosx_"):
        os_name, system, sys_platform = "posix", "Darwin", "darwin"
    else:
        os_name, system, sys_platform = "posix", "Linux", "linux"

    return {
        "implementation_name": "cpython",
        "os_name": os_name,
        "platform_machine": _platform_machine(platform),
        "platform_python_implementation": "CPython",
        "platform_system": system,
        "python_version": target.python_version,
        "sys_platform": sys_platform,
        "extra": extra,
    }


def _marker_applies(
    marker: Marker | None,
    target: TargetEnvironment,
    extra: str = "",
) -> bool:
    if marker is None:
        return True

    unresolved = _marker_variables(marker) & _UNKNOWN_MARKERS

    if unresolved:
        raise _UncertainMetadata(
            "Target cannot reliably evaluate marker variable(s): " + ", ".join(sorted(unresolved))
        )

    try:
        return marker.evaluate(
            environment=_marker_environment(target, extra),
            context="metadata",
        )
    except (UndefinedComparison, UndefinedEnvironmentName, ValueError) as exc:
        raise _UncertainMetadata(f"cannot evaluate marker {marker}: {exc}") from exc


def _parse_requirement(
    text: str,
) -> Requirement:
    try:
        requirement = Requirement(text)
    except InvalidRequirement as exc:
        raise TargetResolutionInputError(f"invalid dependency requirement: {text!r}") from exc

    if requirement.url is not None:
        raise _UncertainMetadata(f"direct URL dependency is outside the PyPI-only scope: {text}")

    if any(item.operator == "===" for item in requirement.specifier):
        raise _UncertainMetadata(f"arbitrary version equality is unsupported: {text}")

    return requirement


def _expand_requirement(
    requirement: Requirement,
) -> tuple[_Requirement, ...]:
    name = str(canonicalize_name(requirement.name))

    extras: list[str | None] = [None]

    if requirement.extras:
        extras = [str(canonicalize_name(extra)) for extra in sorted(requirement.extras)]

    return tuple(
        _Requirement(
            name=name,
            specifier=requirement.specifier,
            extra=extra,
            display=str(requirement),
        )
        for extra in extras
    )


class _Reporter(BaseReporter[_Requirement, _Candidate, str]):
    def __init__(self) -> None:
        self.rounds = 0

    def starting_round(self, index: int) -> None:
        self.rounds = index + 1


class _TargetProvider(AbstractProvider[_Requirement, _Candidate, str]):
    def __init__(
        self,
        source: DistributionMetadataSource,
        target: TargetEnvironment,
        loop: asyncio.AbstractEventLoop,
        stopped: Event,
        limits: ResolutionLimits,
    ) -> None:
        self.source = source
        self.target = target
        self.loop = loop
        self.stopped = stopped
        self.limits = limits
        self.deadline = time.monotonic() + limits.max_seconds

        self.tag_rank = {tag: index for index, tag in enumerate(compatibility_tags(target))}

        self.projects: dict[str, ProjectDistributions | None] = {}
        self.metadata: dict[str, DistributionMetadata | None] = {}
        self.candidates: dict[tuple[str, str, str | None, bool], _Candidate | None] = {}

        self.notes: set[str] = set()
        self.search_truncated = False
        self.metadata_requests = 0

    def _check_budget(self) -> None:
        if self.stopped.is_set():
            raise _ResolutionLimit("resolution was cancelled")

        if time.monotonic() >= self.deadline:
            raise _ResolutionLimit("resolution exceeded its time limit")

    def _await_source(self, coroutine: Coroutine[Any, Any, T]) -> T:
        self._check_budget()
        future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)

        try:
            while True:
                self._check_budget()

                try:
                    return future.result(timeout=0.1)
                except FutureTimeout:
                    continue
        finally:
            if not future.done():
                future.cancel()

    def _project(self, name: str) -> ProjectDistributions | None:
        if name in self.projects:
            return self.projects[name]

        if len(self.projects) >= self.limits.max_projects:
            raise _ResolutionLimit("project lookup limit reached")

        # Reserve the name so every project is counted only once.
        self.projects[name] = None

        try:
            project = self._await_source(self.source.get_project(name))
        except ProjectNotFoundError:
            return None
        except PyPIError as exc:
            self.notes.add(f"{name}: project metadata unavailable ({exc})")
            return None

        self.projects[name] = project
        return project

    def _distribution_metadata(
        self,
        artifact: DistributionFile,
    ) -> DistributionMetadata | None:
        key = f"{artifact.filename}\0{artifact.url}"

        if key in self.metadata:
            return self.metadata[key]

        if artifact.metadata_available is not True:
            self.notes.add(f"{artifact.filename}: separate dependency metadata unavailable")
            self.metadata[key] = None
            return None

        if self.metadata_requests >= self.limits.max_metadata_requests:
            raise _ResolutionLimit("distribution metadata request limit reached")

        self.metadata_requests += 1

        try:
            metadata = self._await_source(self.source.get_distribution_metadata(artifact))
        except PyPIError as exc:
            self.notes.add(f"{artifact.filename}: metadata error ({exc})")
            self.metadata[key] = None
            return None

        if metadata is None:
            self.notes.add(f"{artifact.filename}: dependency metadata unavailable")
            self.metadata[key] = None
            return None

        if not metadata.dependencies_complete:
            self.notes.add(f"{artifact.filename}: dependency declarations are incomplete")
            self.metadata[key] = None
            return None

        self.metadata[key] = metadata
        return metadata

    def _choose_artifact(
        self,
        files: Sequence[DistributionFile],
        allow_yanked: bool,
    ) -> DistributionFile | None:
        wheels: list[tuple[int, str, DistributionFile]] = []
        sdists: list[DistributionFile] = []

        for artifact in files:
            if artifact.yanked and not allow_yanked:
                continue

            python_check = evaluate_requires_python(
                artifact.requires_python,
                self.target,
            )

            if python_check.support is PythonSupport.INCOMPATIBLE:
                continue

            if python_check.support is not PythonSupport.COMPATIBLE:
                self.notes.add(f"{artifact.filename}: Requires-Python is uncertain")
                continue

            if artifact.kind is DistributionKind.SDIST:
                sdists.append(artifact)
                continue

            if artifact.kind is not DistributionKind.WHEEL:
                self.notes.add(f"{artifact.filename}: unsupported distribution filename")
                continue

            try:
                _, _, _, tags = parse_wheel_filename(artifact.filename)
            except InvalidWheelFilename:
                self.notes.add(f"{artifact.filename}: invalid wheel filename")
                continue

            ranks = [self.tag_rank[tag] for tag in tags if tag in self.tag_rank]

            if ranks:
                wheels.append((min(ranks), artifact.filename, artifact))

        if wheels:
            return min(wheels, key=lambda item: (item[0], item[1]))[2]

        if sdists:
            return min(sdists, key=lambda item: item.filename)

        return None

    def _dependencies(
        self,
        metadata: DistributionMetadata,
        extra: str | None,
    ) -> tuple[_Requirement, ...]:
        dependencies: list[_Requirement] = []

        if extra is not None:
            dependencies.append(
                _Requirement(
                    name=metadata.name,
                    specifier=SpecifierSet(f"=={metadata.version}"),
                    extra=None,
                    display=f"{metadata.name}=={metadata.version}",
                )
            )

        for text in metadata.requires_dist:
            try:
                requirement = _parse_requirement(text)
            except TargetResolutionInputError as exc:
                raise _UncertainMetadata(str(exc)) from exc

            applies = _marker_applies(
                requirement.marker,
                self.target,
                extra or "",
            )

            if not applies:
                continue

            if extra is not None:
                # Base dependencies belong to the base-package node.
                base_applies = _marker_applies(
                    requirement.marker,
                    self.target,
                    "",
                )
                if base_applies:
                    continue

            dependencies.extend(_expand_requirement(requirement))

        return tuple(dependencies)

    def _candidate(
        self,
        name: str,
        version: Version,
        files: Sequence[DistributionFile],
        extra: str | None,
        allow_yanked: bool,
    ) -> _Candidate | None:
        key = (name, str(version), extra, allow_yanked)

        if key in self.candidates:
            return self.candidates[key]

        artifact = self._choose_artifact(files, allow_yanked)

        if artifact is None:
            self.candidates[key] = None
            return None

        metadata = self._distribution_metadata(artifact)

        if metadata is None:
            self.candidates[key] = None
            return None

        python_check = evaluate_requires_python(
            metadata.requires_python,
            self.target,
        )

        if python_check.support is PythonSupport.INCOMPATIBLE:
            self.candidates[key] = None
            return None

        if python_check.support is not PythonSupport.COMPATIBLE:
            self.notes.add(f"{artifact.filename}: Core Metadata Requires-Python is uncertain")
            self.candidates[key] = None
            return None

        if extra is not None:
            advertised = {str(canonicalize_name(value)) for value in metadata.provides_extra}

            if extra not in advertised:
                self.candidates[key] = None
                return None

        try:
            dependencies = self._dependencies(metadata, extra)
        except _UncertainMetadata as exc:
            self.notes.add(f"{artifact.filename}: {exc}")
            self.candidates[key] = None
            return None

        candidate = _Candidate(
            name=name,
            version=version,
            artifact=artifact,
            metadata=metadata,
            extra=extra,
            dependencies=dependencies,
        )

        self.candidates[key] = candidate
        return candidate

    def identify(
        self,
        requirement_or_candidate: _Requirement | _Candidate,
    ) -> str:
        return requirement_or_candidate.identifier

    def get_preference(
        self,
        identifier: str,
        resolutions: Mapping[str, _Candidate],
        candidates: Mapping[str, Iterator[_Candidate]],
        information: Mapping[str, Iterator[RequirementInformation[_Requirement, _Candidate]]],
        backtrack_causes: Sequence[RequirementInformation[_Requirement, _Candidate]],
    ) -> tuple[int, str]:
        return (int("[" in identifier), identifier)

    def find_matches(
        self,
        identifier: str,
        requirements: Mapping[str, Iterator[_Requirement]],
        incompatibilities: Mapping[str, Iterator[_Candidate]],
    ) -> Callable[[], Iterator[_Candidate]] | tuple[_Candidate, ...]:
        self._check_budget()

        constraints = tuple(requirements[identifier])
        excluded = set(incompatibilities[identifier])

        if not constraints:
            return ()

        name = constraints[0].name
        extra = constraints[0].extra

        project = self._project(name)

        if project is None:
            return ()

        grouped: dict[Version, list[DistributionFile]] = defaultdict(list)

        for artifact in project.files:
            if artifact.version is None:
                continue

            try:
                version = Version(artifact.version)
            except InvalidVersion:
                self.notes.add(f"{artifact.filename}: invalid published version")
                continue

            grouped[version].append(artifact)

        versions = tuple(
            version
            for version in sorted(grouped, reverse=True)
            if all(constraint.specifier.contains(version) for constraint in constraints)
        )

        # Exact pins may select an otherwise-yanked release.
        allow_yanked = any(
            spec.operator == "==" and not spec.version.endswith(".*")
            for constraint in constraints
            for spec in constraint.specifier
        )

        def iter_candidates() -> Iterator[_Candidate]:
            examined_versions = 0

            for version in versions:
                self._check_budget()

                if examined_versions >= self.limits.max_versions_per_project:
                    self.search_truncated = True
                    raise _ResolutionLimit(f"candidate version limit reached for {name}")

                examined_versions += 1

                candidate = self._candidate(
                    name,
                    version,
                    grouped[version],
                    extra,
                    allow_yanked,
                )

                if candidate is not None and candidate not in excluded:
                    yield candidate

        return iter_candidates

    def is_satisfied_by(
        self,
        requirement: _Requirement,
        candidate: _Candidate,
    ) -> bool:
        return requirement.identifier == candidate.identifier and requirement.specifier.contains(
            candidate.version
        )

    def get_dependencies(
        self,
        candidate: _Candidate,
    ) -> Iterable[_Requirement]:
        return candidate.dependencies


def _base_name(identifier: str) -> str:
    return identifier.partition("[")[0]


def _resolved_packages(
    mapping: Mapping[str, _Candidate],
) -> tuple[ResolvedPackage, ...]:
    extras: dict[str, set[str]] = defaultdict(set)
    base: dict[str, _Candidate] = {}

    for candidate in mapping.values():
        if candidate.extra is None:
            base[candidate.name] = candidate
        else:
            extras[candidate.name].add(candidate.extra)

    return tuple(
        ResolvedPackage(
            name=name,
            version=str(candidate.version),
            artifact=candidate.artifact,
            extras=tuple(sorted(extras[name])),
            source_build_required=(candidate.artifact.kind is DistributionKind.SDIST),
            metadata_hash_verified=candidate.metadata.hash_verified,
        )
        for name, candidate in sorted(base.items())
    )


def _conflict_causes(
    error: ResolutionImpossible[_Requirement, _Candidate],
) -> tuple[str, ...]:
    messages: set[str] = set()

    for information in error.causes:
        parent = information.parent
        source = f"{parent.name}=={parent.version}" if parent is not None else "root requirement"
        messages.add(f"{information.requirement.display} required by {source}")

    return tuple(sorted(messages))


def _resolve_sync(
    requirements: tuple[_Requirement, ...],
    provider: _TargetProvider,
) -> TargetResolutionResult:
    reporter = _Reporter()
    resolver: Resolver[_Requirement, _Candidate, str] = Resolver(
        provider,
        reporter,
    )

    status = TargetResolutionStatus.SOLVED
    selected: tuple[ResolvedPackage, ...] = ()
    edges: tuple[tuple[str, str], ...] = ()
    causes: tuple[str, ...] = ()

    try:
        result = resolver.resolve(
            requirements,
            max_rounds=provider.limits.max_rounds,
        )

        selected = _resolved_packages(result.mapping)

        edges = tuple(
            sorted(
                {
                    (_base_name(parent), _base_name(child))
                    for parent, child in result.graph.iter_edges()
                    if parent is not None
                    and child is not None
                    and _base_name(parent) != _base_name(child)
                }
            )
        )

    except ResolutionImpossible as exc:
        causes = _conflict_causes(exc)

        if provider.search_truncated:
            status = TargetResolutionStatus.LIMIT_REACHED
        elif provider.notes:
            status = TargetResolutionStatus.INDETERMINATE
        else:
            status = TargetResolutionStatus.CONFLICT

    except ResolutionTooDeep:
        status = TargetResolutionStatus.LIMIT_REACHED
        causes = ("Maximum resolver rounds reached",)

    except _ResolutionLimit as exc:
        status = TargetResolutionStatus.LIMIT_REACHED
        causes = (str(exc),)

    return TargetResolutionResult(
        status=status,
        target=provider.target,
        selected=selected,
        roots=tuple(sorted({_base_name(requirement.identifier) for requirement in requirements})),
        search_truncated=provider.search_truncated,
        edges=edges,
        causes=causes,
        notes=tuple(sorted(provider.notes)),
        rounds=reporter.rounds,
        projects_examined=len(provider.projects),
        metadata_requests=provider.metadata_requests,
    )


async def resolve_target(
    requirements: Iterable[str],
    target: TargetEnvironment,
    source: DistributionMetadataSource,
    *,
    limits: ResolutionLimits | None = None,
) -> TargetResolutionResult:
    """Resolve published dependencies for one explicit CPython target."""

    if isinstance(requirements, str):
        raise TargetResolutionInputError("requirements must be a collection of requirement strings")

    chosen_limits = limits or ResolutionLimits()
    roots: list[_Requirement] = []

    try:
        for text in requirements:
            requirement = _parse_requirement(text)

            if _marker_applies(requirement.marker, target):
                roots.extend(_expand_requirement(requirement))

    except _UncertainMetadata as exc:
        return TargetResolutionResult(
            status=TargetResolutionStatus.INDETERMINATE,
            target=target,
            notes=(str(exc),),
        )

    if not roots:
        return TargetResolutionResult(
            status=TargetResolutionStatus.SOLVED,
            target=target,
        )

    loop = asyncio.get_running_loop()
    stopped = Event()

    provider = _TargetProvider(
        source=source,
        target=target,
        loop=loop,
        stopped=stopped,
        limits=chosen_limits,
    )

    worker = asyncio.create_task(
        asyncio.to_thread(
            _resolve_sync,
            tuple(roots),
            provider,
        )
    )

    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        stopped.set()
        # The worker checks the cancellation event while waiting on
        # any async PyPI operation, then exits without leaving an
        # independent resolver running against a closing client.
        try:
            await asyncio.shield(worker)
        except Exception:
            pass
        raise

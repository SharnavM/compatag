from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import InvalidName, canonicalize_name
from packaging.version import InvalidVersion, Version
from resolvelib import (
    AbstractProvider,
    BaseReporter,
    ResolutionImpossible,
    ResolutionTooDeep,
    Resolver,
)
from resolvelib.resolvers import Criterion
from resolvelib.structs import RequirementInformation


DEFAULT_MAX_ROUNDS = 100
MAX_ALLOWED_ROUNDS = 1000


class OfflineResolverInputError(ValueError):
    """The offline resolver received invalid or unsupported input."""


class UnsupportedRequirementError(OfflineResolverInputError):
    """A requirement uses a feature not implemented in M12."""


class IncompleteMetadataError(OfflineResolverInputError):
    """Candidate dependencies are not known to be complete."""


class OfflineResolutionStatus(StrEnum):
    SOLVED = "solved"
    CONFLICT = "conflict"
    LIMIT_REACHED = "limit_reached"


def _normalize_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise OfflineResolverInputError("package name cannot be empty")

    try:
        return str(canonicalize_name(name.strip(), validate=True))
    except InvalidName as exc:
        raise OfflineResolverInputError(f"invalid Python package name: {name!r}") from exc


def _parse_requirement(value: str) -> Requirement:
    if not isinstance(value, str) or not value.strip():
        raise OfflineResolverInputError("requirement cannot be empty")

    try:
        requirement = Requirement(value)
    except InvalidRequirement as exc:
        raise OfflineResolverInputError(f"invalid requirement: {value!r}") from exc

    if requirement.url is not None:
        raise UnsupportedRequirementError(
            f"direct URL requirements are not supported in M12: {value!r}"
        )

    if requirement.extras:
        raise UnsupportedRequirementError(f"extras are not supported in M12: {value!r}")

    if requirement.marker is not None:
        raise UnsupportedRequirementError(
            f"environment markers are not supported in M12: {value!r}"
        )

    return requirement


@dataclass(frozen=True, slots=True)
class OfflineCandidate:
    name: str
    version: str
    requires_dist: tuple[str, ...] = ()
    dependencies_complete: bool = True

    def __post_init__(self) -> None:
        normalized_name = _normalize_name(self.name)

        try:
            parsed_version = Version(self.version)
        except (InvalidVersion, TypeError) as exc:
            raise OfflineResolverInputError(
                f"invalid version {self.version!r} for {normalized_name}"
            ) from exc

        if not self.dependencies_complete:
            raise IncompleteMetadataError(
                f"dependencies are incomplete for {normalized_name}=={parsed_version}"
            )

        if isinstance(self.requires_dist, str):
            raise OfflineResolverInputError(
                "requires_dist must be a collection of requirement strings"
            )

        requirements = tuple(str(_parse_requirement(value)) for value in self.requires_dist)

        object.__setattr__(self, "name", normalized_name)
        object.__setattr__(self, "version", str(parsed_version))
        object.__setattr__(self, "requires_dist", requirements)

    @property
    def parsed_version(self) -> Version:
        return Version(self.version)


class OfflineRepository:
    def __init__(
        self,
        packages: Mapping[str, Sequence[OfflineCandidate]],
    ) -> None:
        normalized: dict[str, tuple[OfflineCandidate, ...]] = {}

        for raw_name, candidates in packages.items():
            name = _normalize_name(raw_name)

            if name in normalized:
                raise OfflineResolverInputError(
                    f"duplicate project entry after normalization: {name}"
                )

            versions: set[Version] = set()
            checked: list[OfflineCandidate] = []

            for candidate in candidates:
                if candidate.name != name:
                    raise OfflineResolverInputError(
                        f"candidate {candidate.name} does not belong to project {name}"
                    )

                version = candidate.parsed_version

                if version in versions:
                    raise OfflineResolverInputError(
                        f"duplicate candidate version: {name}=={version}"
                    )

                versions.add(version)
                checked.append(candidate)

            normalized[name] = tuple(
                sorted(
                    checked,
                    key=lambda candidate: candidate.parsed_version,
                    reverse=True,
                )
            )

        self._packages = normalized

    def candidates_for(self, name: str) -> tuple[OfflineCandidate, ...]:
        return self._packages.get(_normalize_name(name), ())


@dataclass(frozen=True, slots=True)
class ConflictCause:
    requirement: str
    required_by: str | None


@dataclass(frozen=True, slots=True)
class OfflineResolutionResult:
    status: OfflineResolutionStatus
    selected: tuple[OfflineCandidate, ...] = ()
    edges: tuple[tuple[str, str], ...] = ()
    causes: tuple[ConflictCause, ...] = ()
    rounds: int = 0
    rejected_candidates: int = 0

    @property
    def versions(self) -> dict[str, str]:
        return {candidate.name: candidate.version for candidate in self.selected}


class _OfflineProvider(AbstractProvider[Requirement, OfflineCandidate, str]):
    def __init__(self, repository: OfflineRepository) -> None:
        self._repository = repository

    def identify(
        self,
        requirement_or_candidate: Requirement | OfflineCandidate,
    ) -> str:
        return _normalize_name(requirement_or_candidate.name)

    def get_preference(
        self,
        identifier: str,
        resolutions: Mapping[str, OfflineCandidate],
        candidates: Mapping[str, Iterator[OfflineCandidate]],
        information: Mapping[
            str,
            Iterator[RequirementInformation[Requirement, OfflineCandidate]],
        ],
        backtrack_causes: Sequence[RequirementInformation[Requirement, OfflineCandidate]],
    ) -> tuple[int, str]:
        # Resolve projects with fewer available candidates first.
        # This is a deterministic heuristic, not a correctness rule.
        return (
            len(self._repository.candidates_for(identifier)),
            identifier,
        )

    def find_matches(
        self,
        identifier: str,
        requirements: Mapping[str, Iterator[Requirement]],
        incompatibilities: Mapping[str, Iterator[OfflineCandidate]],
    ) -> list[OfflineCandidate]:
        constraints = tuple(requirements[identifier])
        excluded = set(incompatibilities[identifier])

        return [
            candidate
            for candidate in self._repository.candidates_for(identifier)
            if candidate not in excluded
            and all(self.is_satisfied_by(requirement, candidate) for requirement in constraints)
        ]

    def is_satisfied_by(
        self,
        requirement: Requirement,
        candidate: OfflineCandidate,
    ) -> bool:
        if _normalize_name(requirement.name) != candidate.name:
            return False

        return requirement.specifier.contains(candidate.parsed_version)

    def get_dependencies(
        self,
        candidate: OfflineCandidate,
    ) -> Iterable[Requirement]:
        return tuple(_parse_requirement(value) for value in candidate.requires_dist)


class _OfflineReporter(BaseReporter[Requirement, OfflineCandidate, str]):
    def __init__(self) -> None:
        self.rounds = 0
        self.rejected_candidates = 0

    def starting_round(self, index: int) -> None:
        self.rounds = index + 1

    def rejecting_candidate(
        self,
        criterion: Criterion[Requirement, OfflineCandidate],
        candidate: OfflineCandidate,
    ) -> None:
        self.rejected_candidates += 1


def _conflict_causes(
    error: ResolutionImpossible[Requirement, OfflineCandidate],
) -> tuple[ConflictCause, ...]:
    unique = {
        ConflictCause(
            requirement=str(information.requirement),
            required_by=(
                f"{information.parent.name}=={information.parent.version}"
                if information.parent is not None
                else None
            ),
        )
        for information in error.causes
    }

    return tuple(
        sorted(
            unique,
            key=lambda cause: (
                cause.requirement,
                cause.required_by or "",
            ),
        )
    )


def resolve_offline(
    requirements: Iterable[str],
    repository: OfflineRepository,
    *,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
) -> OfflineResolutionResult:
    """Resolve declared version constraints using in-memory candidates."""

    if (
        isinstance(max_rounds, bool)
        or not isinstance(max_rounds, int)
        or not 1 <= max_rounds <= MAX_ALLOWED_ROUNDS
    ):
        raise OfflineResolverInputError(f"max_rounds must be between 1 and {MAX_ALLOWED_ROUNDS}")

    if isinstance(requirements, str):
        raise OfflineResolverInputError("requirements must be an iterable of requirement strings")

    parsed_requirements = tuple(_parse_requirement(value) for value in requirements)

    if not parsed_requirements:
        return OfflineResolutionResult(status=OfflineResolutionStatus.SOLVED)

    provider = _OfflineProvider(repository)
    reporter = _OfflineReporter()

    resolver: Resolver[
        Requirement,
        OfflineCandidate,
        str,
    ] = Resolver(provider, reporter)

    try:
        result = resolver.resolve(
            parsed_requirements,
            max_rounds=max_rounds,
        )

    except ResolutionImpossible as exc:
        return OfflineResolutionResult(
            status=OfflineResolutionStatus.CONFLICT,
            causes=_conflict_causes(exc),
            rounds=reporter.rounds,
            rejected_candidates=reporter.rejected_candidates,
        )

    except ResolutionTooDeep:
        return OfflineResolutionResult(
            status=OfflineResolutionStatus.LIMIT_REACHED,
            rounds=reporter.rounds,
            rejected_candidates=reporter.rejected_candidates,
        )

    selected = tuple(
        sorted(
            result.mapping.values(),
            key=lambda candidate: candidate.name,
        )
    )

    edges = tuple(
        sorted(
            (parent, child)
            for parent, child in result.graph.iter_edges()
            if parent is not None and child is not None
        )
    )

    return OfflineResolutionResult(
        status=OfflineResolutionStatus.SOLVED,
        selected=selected,
        edges=edges,
        rounds=reporter.rounds,
        rejected_candidates=reporter.rejected_candidates,
    )

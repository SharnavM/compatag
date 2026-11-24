from __future__ import annotations

import asyncio
from typing import Literal

from pydantic import BaseModel, ConfigDict

from compatag.limits import validate_manifest_requirement_count
from compatag.manifests import (
    ManifestFormat,
    ManifestIssue,
    ParsedManifest,
)
from compatag.python_compat import (
    PythonSupport,
    evaluate_requires_python,
)
from compatag.resolved_compare import (
    ResolvedTargetComparison,
    compare_target_results,
)
from compatag.target_resolver import (
    DistributionMetadataSource,
    ResolutionLimits,
    TargetResolutionResult,
    TargetResolutionStatus,
    resolve_target,
)
from compatag.targets import TargetEnvironment


EVIDENCE_SCOPE = (
    "Transitive resolution uses published distribution artifacts and "
    "declared dependency metadata. It does not install packages, "
    "build source distributions, run tests, or guarantee runtime "
    "compatibility."
)


class ResolvedManifestInputError(ValueError):
    """The manifest cannot be used for a complete transitive analysis."""


class ResolvedManifestAudit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    analysis_mode: Literal["transitive"] = "transitive"
    manifest_format: ManifestFormat
    project_name: str | None
    selected_extras: tuple[str, ...]
    requirements_found: int
    manifest_complete: bool
    issues: tuple[ManifestIssue, ...]
    project_requires_python: str | None

    target: TargetEnvironment
    resolution: TargetResolutionResult

    evidence_scope: str = EVIDENCE_SCOPE


class ResolvedManifestComparison(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    analysis_mode: Literal["transitive"] = "transitive"
    manifest_format: ManifestFormat
    project_name: str | None
    selected_extras: tuple[str, ...]
    requirements_found: int
    manifest_complete: bool
    issues: tuple[ManifestIssue, ...]
    project_requires_python: str | None

    from_target: TargetEnvironment
    to_target: TargetEnvironment
    comparison: ResolvedTargetComparison

    evidence_scope: str = EVIDENCE_SCOPE


def _validated_requirements(
    manifest: ParsedManifest,
) -> tuple[str, ...]:
    validate_manifest_requirement_count(len(manifest.requirements))

    if not manifest.is_complete:
        errors = [
            f"{issue.code.value}: {issue.message}"
            for issue in manifest.issues
            if issue.severity.value == "error"
        ]

        details = "; ".join(errors[:5])

        if len(errors) > 5:
            details += f"; and {len(errors) - 5} more error(s)"

        raise ResolvedManifestInputError(
            "Transitive resolution requires a complete manifest. " + details
        )

    return tuple(requirement.text for requirement in manifest.requirements)


async def _resolve_manifest_target(
    requirements: tuple[str, ...],
    project_requires_python: str | None,
    target: TargetEnvironment,
    source: DistributionMetadataSource,
    limits: ResolutionLimits | None,
) -> TargetResolutionResult:
    if project_requires_python is not None:
        check = evaluate_requires_python(
            project_requires_python,
            target,
        )

        if check.support is PythonSupport.INCOMPATIBLE:
            return TargetResolutionResult(
                status=TargetResolutionStatus.CONFLICT,
                target=target,
                causes=(
                    "Project Requires-Python "
                    f"{project_requires_python!r} excludes "
                    f"CPython {target.python_version}.",
                ),
            )

        if check.support is not PythonSupport.COMPATIBLE:
            return TargetResolutionResult(
                status=TargetResolutionStatus.INDETERMINATE,
                target=target,
                notes=(check.reason or "Project Requires-Python could not be verified.",),
            )

    return await resolve_target(
        requirements,
        target,
        source,
        limits=limits,
    )


async def resolve_manifest(
    manifest: ParsedManifest,
    target: TargetEnvironment,
    source: DistributionMetadataSource,
    *,
    limits: ResolutionLimits | None = None,
) -> ResolvedManifestAudit:
    """Resolve all supported declared dependencies of one manifest."""

    requirements = _validated_requirements(manifest)

    resolution = await _resolve_manifest_target(
        requirements,
        manifest.requires_python,
        target,
        source,
        limits,
    )

    return ResolvedManifestAudit(
        manifest_format=manifest.format,
        project_name=manifest.project_name,
        selected_extras=manifest.selected_extras,
        requirements_found=len(manifest.requirements),
        manifest_complete=manifest.is_complete,
        issues=manifest.issues,
        project_requires_python=manifest.requires_python,
        target=target,
        resolution=resolution,
    )


async def compare_resolved_manifest(
    manifest: ParsedManifest,
    from_target: TargetEnvironment,
    to_target: TargetEnvironment,
    source: DistributionMetadataSource,
    *,
    limits: ResolutionLimits | None = None,
) -> ResolvedManifestComparison:
    """Resolve each target independently and compare the results."""

    requirements = _validated_requirements(manifest)

    before, after = await asyncio.gather(
        _resolve_manifest_target(
            requirements,
            manifest.requires_python,
            from_target,
            source,
            limits,
        ),
        _resolve_manifest_target(
            requirements,
            manifest.requires_python,
            to_target,
            source,
            limits,
        ),
    )

    comparison = compare_target_results(before, after)

    return ResolvedManifestComparison(
        manifest_format=manifest.format,
        project_name=manifest.project_name,
        selected_extras=manifest.selected_extras,
        requirements_found=len(manifest.requirements),
        manifest_complete=manifest.is_complete,
        issues=manifest.issues,
        project_requires_python=manifest.requires_python,
        from_target=from_target,
        to_target=to_target,
        comparison=comparison,
    )

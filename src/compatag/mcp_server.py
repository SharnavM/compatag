from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib.metadata import version as distribution_version
from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from compatag.analyzer import (
    PackageCheckResult,
)
from compatag.analyzer import (
    check_package as analyze_package,
)
from compatag.audit import (
    AuditVerbosity,
    ManifestAuditResult,
)
from compatag.audit import (
    audit_manifest as run_manifest_audit,
)
from compatag.compare import (
    ComparisonVerbosity,
    TargetComparisonResult,
)
from compatag.compare import (
    compare_targets as run_target_comparison,
)
from compatag.resolved_workflows import (
    ResolvedManifestInputError,
    compare_resolved_manifest,
    resolve_manifest,
)
from compatag.limits import (
    MAX_ANALYSIS_CONCURRENCY,
    MAX_EXTRA_GROUPS,
    MAX_EXTRA_NAME_LENGTH,
    MAX_MANIFEST_BYTES,
    MAX_REQUIREMENT_TEXT_LENGTH,
    ResourceLimitError,
    validate_manifest_payload,
    validate_manifest_requirement_count,
)
from compatag.manifests import (
    ManifestFormat,
    ParsedManifest,
    parse_pyproject,
    parse_requirements,
)
from compatag.pypi import (
    ProjectSource,
    PyPIClient,
)
from compatag.targets import TargetEnvironment

RequirementText = Annotated[
    str,
    Field(
        min_length=1,
        max_length=MAX_REQUIREMENT_TEXT_LENGTH,
        description=("A PEP 508 Python requirement, for example 'numpy>=2,<3'."),
    ),
]

ManifestText = Annotated[
    str,
    Field(
        min_length=1,
        max_length=MAX_MANIFEST_BYTES,
        description=("The full dependency manifest contents. Pass text, not a filesystem path."),
    ),
]

ConcurrencyLimit = Annotated[
    int,
    Field(
        ge=1,
        le=MAX_ANALYSIS_CONCURRENCY,
        description=("Maximum number of package checks allowed to run concurrently."),
    ),
]

ExtraName = Annotated[
    str,
    Field(
        min_length=1,
        max_length=MAX_EXTRA_NAME_LENGTH,
    ),
]


ExtraSelection = Annotated[
    list[ExtraName],
    Field(
        max_length=MAX_EXTRA_GROUPS,
    ),
]


@dataclass(frozen=True)
class ServerContext:
    project_source: PyPIClient


@asynccontextmanager
async def _server_lifespan(
    _server: MCPServer,
) -> AsyncIterator[ServerContext]:
    async with PyPIClient() as project_source:
        yield ServerContext(project_source=project_source)


_TOOL_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    open_world_hint=True,
)


_SERVER_INSTRUCTIONS = (
    "Compatag analyzes published PyPI distribution artifacts and "
    "declared dependencies for explicit CPython targets. "
    "Use check_package for a single requirement. "
    "Use audit_manifest for a manifest or compare_targets for migration. "
    "By default, these tools perform direct-dependency checks. "
    "Set resolve_transitive=true on audit_manifest or compare_targets "
    "to resolve transitive dependencies and identify version conflicts, "
    "dependency graph changes, and source-build risks. "
    "Resolution uses published metadata; it does not install packages, "
    "build source distributions, execute code, or guarantee runtime "
    "compatibility."
)


mcp = MCPServer(
    "compatag",
    title="Compatag",
    description=("Preflight Python package compatibility across deployment targets."),
    instructions=_SERVER_INSTRUCTIONS,
    version=distribution_version("compatag"),
    lifespan=_server_lifespan,
)


@mcp.tool(
    title="Check package compatibility",
    description=(
        "Check one direct PyPI requirement against an explicit CPython "
        "deployment target. Use this before adding, upgrading, pinning, "
        "or diagnosing one dependency. The result describes published "
        "wheel or source-distribution evidence and does not resolve "
        "transitive dependencies."
    ),
    annotations=_TOOL_ANNOTATIONS,
)
async def check_package(
    requirement: RequirementText,
    target: TargetEnvironment,
    ctx: Context[ServerContext],
) -> PackageCheckResult:
    return await analyze_package(
        requirement,
        target,
        ctx.request_context.lifespan_context.project_source,
    )


@mcp.tool(
    title="Audit dependency manifest",
    description=(
        "Audit requirements-style text or a PEP 621 pyproject against "
        "an explicit CPython target. Pass manifest contents, not a path. "
        "Default: direct dependencies. Set resolve_transitive=true "
        "to resolve declared transitive dependencies and report "
        "conflicts, selected artifacts, and source-build risks. "
        "max_concurrency and verbosity apply to direct mode."
    ),
    annotations=_TOOL_ANNOTATIONS,
)
async def audit_manifest(
    manifest_text: ManifestText,
    target: TargetEnvironment,
    ctx: Context[ServerContext],
    manifest_type: ManifestFormat = ManifestFormat.REQUIREMENTS,
    extras: ExtraSelection | None = None,
    verbosity: AuditVerbosity = AuditVerbosity.PROBLEMS,
    max_concurrency: ConcurrencyLimit = 8,
    resolve_transitive: bool = False,
) -> dict[str, Any]:
    manifest = _parse_manifest(
        manifest_text,
        manifest_type,
        extras,
    )

    source = ctx.request_context.lifespan_context.project_source

    if resolve_transitive:
        if max_concurrency != 8:
            raise ToolError(
                "max_concurrency applies to direct checks only; "
                "omit it when resolve_transitive=true"
            )

        try:
            result = await resolve_manifest(
                manifest,
                target,
                source,
            )
        except (ResolvedManifestInputError, ResourceLimitError) as exc:
            raise ToolError(str(exc)) from exc

        return result.model_dump(mode="json")

    result = await run_manifest_audit(
        manifest,
        target,
        source,
        verbosity=verbosity,
        max_concurrency=max_concurrency,
    )

    return result.model_dump(mode="json")


@mcp.tool(
    title="Compare deployment targets",
    description=(
        "Compare the same dependency manifest across two CPython targets. "
        "Default: direct-dependency comparison. Set "
        "resolve_transitive=true to independently resolve both targets "
        "and compare selected versions, published artifacts, dependency "
        "paths, conflicts, and source-build risks. "
        "Pass manifest contents, not a filesystem path. "
        "max_concurrency and verbosity apply to direct mode."
    ),
    annotations=_TOOL_ANNOTATIONS,
)
async def compare_targets(
    manifest_text: ManifestText,
    from_target: TargetEnvironment,
    to_target: TargetEnvironment,
    ctx: Context[ServerContext],
    manifest_type: ManifestFormat = ManifestFormat.REQUIREMENTS,
    extras: ExtraSelection | None = None,
    verbosity: ComparisonVerbosity = ComparisonVerbosity.CHANGES,
    max_concurrency: ConcurrencyLimit = 8,
    resolve_transitive: bool = False,
) -> dict[str, Any]:
    manifest = _parse_manifest(
        manifest_text,
        manifest_type,
        extras,
    )

    source = ctx.request_context.lifespan_context.project_source

    if resolve_transitive:
        if max_concurrency != 8:
            raise ToolError(
                "max_concurrency applies to direct checks only; "
                "omit it when resolve_transitive=true"
            )

        try:
            result = await compare_resolved_manifest(
                manifest,
                from_target,
                to_target,
                source,
            )
        except (ResolvedManifestInputError, ResourceLimitError) as exc:
            raise ToolError(str(exc)) from exc

        return result.model_dump(mode="json")

    result = await run_target_comparison(
        manifest,
        from_target,
        to_target,
        source,
        verbosity=verbosity,
        max_concurrency=max_concurrency,
    )

    return result.model_dump(mode="json")


def _parse_manifest(
    manifest_text: str,
    manifest_type: ManifestFormat,
    extras: list[str] | None,
) -> ParsedManifest:
    try:
        validate_manifest_payload(manifest_text)
    except ResourceLimitError as exc:
        raise ToolError(str(exc)) from exc

    selected_extras = tuple(extras or ())

    if manifest_type is ManifestFormat.REQUIREMENTS:
        if selected_extras:
            raise ToolError("extras can only be selected for pyproject manifests")

        manifest = parse_requirements(manifest_text)
    else:
        manifest = parse_pyproject(
            manifest_text,
            extras=selected_extras,
        )

    try:
        validate_manifest_requirement_count(len(manifest.requirements))
    except ResourceLimitError as exc:
        raise ToolError(str(exc)) from exc

    return manifest


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

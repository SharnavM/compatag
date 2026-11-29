from __future__ import annotations

from compatag.audit import AuditVerbosity
from compatag.compare import ComparisonVerbosity
from compatag.resolved_compare import MigrationOutcome
from compatag.resolved_workflows import (
    ResolvedManifestAudit,
    ResolvedManifestComparison,
)
from compatag.target_resolver import TargetResolutionStatus
from compatag.targets import TargetEnvironment


def _target_label(target: TargetEnvironment) -> str:
    return f"CPython {target.python_version} / {target.platform}"


def resolved_audit_exit_code(
    result: ResolvedManifestAudit,
    *,
    strict: bool,
) -> int:
    status = result.resolution.status

    if status is TargetResolutionStatus.CONFLICT:
        return 1

    if status in (
        TargetResolutionStatus.INDETERMINATE,
        TargetResolutionStatus.LIMIT_REACHED,
    ):
        return 2

    has_source_build = any(package.source_build_required for package in result.resolution.selected)

    return 1 if strict and has_source_build else 0


def resolved_comparison_exit_code(
    result: ResolvedManifestComparison,
) -> int:
    outcome = result.comparison.outcome

    if outcome in (
        MigrationOutcome.REGRESSION,
        MigrationOutcome.MIXED,
        MigrationOutcome.BOTH_UNRESOLVABLE,
    ):
        return 1

    if outcome in (
        MigrationOutcome.INDETERMINATE,
        MigrationOutcome.LIMIT_REACHED,
    ):
        return 2

    return 0


def print_resolved_audit(
    result: ResolvedManifestAudit,
    *,
    json_output: bool,
    verbosity: AuditVerbosity,
) -> None:
    if json_output:
        print(result.model_dump_json(indent=2))
        return

    resolution = result.resolution
    packages = resolution.selected

    source_builds = tuple(package for package in packages if package.source_build_required)

    unverified = tuple(package for package in packages if not package.metadata_hash_verified)

    print("Analysis:          Transitive dependency resolution")
    print(f"Target:            {_target_label(result.target)}")
    print(f"Manifest:          {result.manifest_format.value}")
    print(f"Manifest complete: {result.manifest_complete}")
    print(f"Requirements:      {result.requirements_found}")
    print(f"Resolution:        {resolution.status.value.upper()}")
    print(f"Selected packages: {len(packages)}")
    print(f"Source builds:     {len(source_builds)}")
    print(f"Metadata unchecked: {len(unverified)}")
    print(f"Projects examined: {resolution.projects_examined}")
    print(f"Metadata requests: {resolution.metadata_requests}")
    print(f"Resolver rounds:   {resolution.rounds}")

    if result.project_name:
        print(f"Project:           {result.project_name}")

    if result.project_requires_python:
        print(f"Project Python:    {result.project_requires_python}")

    if packages:
        if verbosity is AuditVerbosity.ALL:
            visible = packages
        else:
            visible = tuple(
                package
                for package in packages
                if (package.source_build_required or not package.metadata_hash_verified)
            )

        if visible:
            print("\nPackages:")

            for package in visible:
                print(f"- {package.name}=={package.version}")
                print(f"  Artifact: {package.artifact.filename}")

                if package.extras:
                    print(f"  Extras: {', '.join(package.extras)}")

                if package.source_build_required:
                    print("  Warning: source build required")

                if not package.metadata_hash_verified:
                    print("  Note: separate metadata hash was not verified")

    if result.issues:
        print("\nManifest notices:")

        for issue in result.issues:
            print(f"- [{issue.severity.value}] {issue.code.value}: {issue.message}")

    if resolution.causes:
        print("\nResolution causes:")

        for cause in resolution.causes:
            print(f"- {cause}")

    if resolution.notes:
        print("\nResolution notes:")

        for note in resolution.notes:
            print(f"- {note}")

    print(f"\nScope: {result.evidence_scope}")


def print_resolved_comparison(
    result: ResolvedManifestComparison,
    *,
    json_output: bool,
    verbosity: ComparisonVerbosity,
) -> None:
    if json_output:
        print(result.model_dump_json(indent=2))
        return

    comparison = result.comparison

    print("Analysis:          Resolved dependency migration")
    print(f"From:              {_target_label(result.from_target)}")
    print(f"To:                {_target_label(result.to_target)}")
    print(f"Manifest:          {result.manifest_format.value}")
    print(f"Requirements:      {result.requirements_found}")

    print(
        "Resolution:        "
        f"{comparison.from_resolution.status.value} -> "
        f"{comparison.to_resolution.status.value}"
    )

    print(f"Outcome:           {comparison.outcome.value.upper()}")

    print(
        "Selected packages: "
        f"{len(comparison.from_resolution.selected)} -> "
        f"{len(comparison.to_resolution.selected)}"
    )

    if result.project_requires_python:
        print(f"Project Python:    {result.project_requires_python}")

    if result.issues:
        print("\nManifest notices:")

        for issue in result.issues:
            print(f"- [{issue.severity.value}] {issue.code.value}: {issue.message}")

    if comparison.package_changes:
        print("\nPackage changes:")

        for change in comparison.package_changes:
            print(f"- [{change.kind.value}] {change.name}")

            if change.kind.value == "added":
                print(f"  Selected: {change.after_version}")

            elif change.kind.value == "removed":
                print(f"  Removed: {change.before_version}")

            if change.version_changed:
                print(f"  Version: {change.before_version} -> {change.after_version}")

            if change.artifact_changed:
                print(f"  Artifact: {change.before_artifact} -> {change.after_artifact}")

            if change.extras_changed:
                print(f"  Extras: {change.before_extras} -> {change.after_extras}")

            if change.before_path:
                print("  Before path: " + " -> ".join(change.before_path))

            if change.after_path:
                print("  After path:  " + " -> ".join(change.after_path))

    if comparison.edge_changes:
        print("\nDependency relationship changes:")

        for edge_change in comparison.edge_changes:
            path = " -> ".join(edge_change.dependency_path)

            print(f"- [{edge_change.kind.value}] {path}")

    if comparison.source_build_introduced:
        print("\nNew source-build risks:")

        for name in comparison.source_build_introduced:
            print(f"- {name}")

    if comparison.source_build_removed:
        print("\nRemoved source-build risks:")

        for name in comparison.source_build_removed:
            print(f"- {name}")

    if verbosity is ComparisonVerbosity.ALL:
        print("\nSource target packages:")

        for package in comparison.from_resolution.selected:
            print(f"- {package.name}=={package.version}")

        print("\nDestination target packages:")

        for package in comparison.to_resolution.selected:
            print(f"- {package.name}=={package.version}")

    if comparison.notes:
        print("\nComparison notes:")

        for note in comparison.notes:
            print(f"- {note}")

    print(f"\nScope: {result.evidence_scope}")

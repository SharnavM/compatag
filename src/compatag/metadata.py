from __future__ import annotations

from packaging.metadata import Metadata
from packaging.utils import (
    InvalidSdistFilename,
    InvalidWheelFilename,
    canonicalize_name,
    parse_sdist_filename,
    parse_wheel_filename,
)
from pydantic import BaseModel, ConfigDict

from compatag.distributions import DistributionFile, DistributionKind


class MetadataParseError(ValueError):
    """Distribution metadata could not be interpreted reliably."""


class DistributionMetadata(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
    )

    filename: str
    name: str
    version: str
    metadata_version: str

    requires_python: str | None = None
    requires_dist: tuple[str, ...] = ()
    provides_extra: tuple[str, ...] = ()
    dynamic: tuple[str, ...] = ()

    dependencies_complete: bool
    hash_verified: bool = False


def parse_distribution_metadata(
    contents: bytes,
    distribution: DistributionFile,
) -> DistributionMetadata:
    try:
        metadata = Metadata.from_email(
            contents,
            validate=True,
        )
    except (ExceptionGroup, ValueError) as exc:
        raise MetadataParseError(f"invalid Core Metadata for {distribution.filename}") from exc

    try:
        if distribution.kind is DistributionKind.WHEEL:
            expected_name, expected_version, _, _ = parse_wheel_filename(distribution.filename)
        elif distribution.kind is DistributionKind.SDIST:
            expected_name, expected_version = parse_sdist_filename(distribution.filename)
        else:
            raise MetadataParseError("metadata requires a recognized wheel or sdist")
    except (
        InvalidWheelFilename,
        InvalidSdistFilename,
    ) as exc:
        raise MetadataParseError(f"invalid distribution filename: {distribution.filename}") from exc

    actual_name = str(canonicalize_name(metadata.name))

    if actual_name != str(expected_name):
        raise MetadataParseError(
            f"metadata project name {actual_name!r} does not match {expected_name!s}"
        )

    if metadata.version != expected_version:
        raise MetadataParseError(
            f"metadata version {metadata.version!s} does not match {expected_version!s}"
        )

    requirements = tuple(str(requirement) for requirement in (metadata.requires_dist or []))

    extras = tuple(metadata.provides_extra or [])

    dynamic = tuple(metadata.dynamic or [])

    metadata_version = str(metadata.metadata_version)

    major, minor = (int(part) for part in metadata_version.split("."))

    dependencies_complete = distribution.kind is DistributionKind.WHEEL or (
        (major, minor) >= (2, 2) and "requires-dist" not in dynamic
    )

    return DistributionMetadata(
        filename=distribution.filename,
        name=actual_name,
        version=str(metadata.version),
        metadata_version=metadata_version,
        requires_python=(
            str(metadata.requires_python) if metadata.requires_python is not None else None
        ),
        requires_dist=requirements,
        provides_extra=extras,
        dynamic=dynamic,
        dependencies_complete=dependencies_complete,
    )

from __future__ import annotations

from packaging.metadata import InvalidMetadata, Metadata, parse_email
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
    critical_headers = {
        "metadata-version",
        "name",
        "version",
        "requires-python",
        "requires-dist",
        "provides-extra",
        "dynamic",
    }

    try:
        raw, unparsed = parse_email(contents)

        invalid_headers = sorted(critical_headers.intersection(unparsed))

        if invalid_headers:
            raise MetadataParseError(
                "unreadable dependency-relevant field(s): " + ", ".join(invalid_headers)
            )

        metadata = Metadata.from_raw(
            raw,
            validate=False,
        )

        metadata_version = str(metadata.metadata_version)
        actual_name = str(canonicalize_name(metadata.name, validate=True))
        actual_version = metadata.version

        requires_python = (
            str(metadata.requires_python) if metadata.requires_python is not None else None
        )

        requirements = tuple(str(requirement) for requirement in (metadata.requires_dist or ()))

        extras = tuple(str(extra) for extra in (metadata.provides_extra or ()))

        dynamic = tuple(metadata.dynamic or ())

        major, minor = (int(part) for part in metadata_version.split("."))

    except (InvalidMetadata, ValueError, ExceptionGroup) as exc:
        raise MetadataParseError(
            f"invalid dependency metadata for {distribution.filename}: {exc}"
        ) from exc

    try:
        if distribution.kind is DistributionKind.WHEEL:
            expected_name, expected_version, _, _ = parse_wheel_filename(distribution.filename)
        elif distribution.kind is DistributionKind.SDIST:
            expected_name, expected_version = parse_sdist_filename(distribution.filename)
        else:
            raise MetadataParseError("metadata requires a recognized wheel or sdist")

    except (InvalidWheelFilename, InvalidSdistFilename) as exc:
        raise MetadataParseError(f"invalid distribution filename: {distribution.filename}") from exc

    if actual_name != str(expected_name):
        raise MetadataParseError(
            f"metadata project name {actual_name!r} does not match {expected_name!s}"
        )

    if actual_version != expected_version:
        raise MetadataParseError(
            f"metadata version {actual_version!s} does not match {expected_version!s}"
        )

    dependencies_complete = distribution.kind is DistributionKind.WHEEL or (
        (major, minor) >= (2, 2) and "requires-dist" not in dynamic
    )

    return DistributionMetadata(
        filename=distribution.filename,
        name=actual_name,
        version=str(actual_version),
        metadata_version=metadata_version,
        requires_python=requires_python,
        requires_dist=requirements,
        provides_extra=extras,
        dynamic=dynamic,
        dependencies_complete=dependencies_complete,
    )

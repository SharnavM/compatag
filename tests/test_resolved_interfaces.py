from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

import pytest
from mcp import Client

import compatag.cli as cli
import compatag.mcp_server as mcp_server
from compatag.distributions import (
    DistributionFile,
    DistributionKind,
    ProjectDistributions,
)
from compatag.manifests import parse_pyproject, parse_requirements
from compatag.metadata import DistributionMetadata
from compatag.resolved_workflows import (
    ResolvedManifestInputError,
    compare_resolved_manifest,
    resolve_manifest,
)
from compatag.target_resolver import TargetResolutionStatus
from compatag.targets import TargetEnvironment


WINDOWS = TargetEnvironment(
    python_version="3.11",
    platform="win_amd64",
)

LINUX = TargetEnvironment(
    python_version="3.11",
    platform="manylinux_2_17_aarch64",
)


class MemorySource:
    def __init__(self) -> None:
        self.files: dict[str, list[DistributionFile]] = defaultdict(list)
        self.metadata: dict[str, DistributionMetadata | None] = {}

        self.project_requests = 0
        self.metadata_requests = 0

    async def __aenter__(self) -> MemorySource:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object,
    ) -> None:
        return None

    def add(
        self,
        name: str,
        version: str = "1.0",
        *,
        dependencies: tuple[str, ...] = (),
        extras: tuple[str, ...] = (),
        source_build: bool = False,
        metadata_available: bool = True,
        dependencies_complete: bool = True,
    ) -> None:
        normalized_filename_name = name.replace("-", "_")

        filename = (
            f"{normalized_filename_name}-{version}.tar.gz"
            if source_build
            else (f"{normalized_filename_name}-{version}-py3-none-any.whl")
        )

        kind = DistributionKind.SDIST if source_build else DistributionKind.WHEEL

        artifact = DistributionFile(
            filename=filename,
            url=f"https://files.pythonhosted.org/{filename}",
            version=version,
            kind=kind,
            hashes={},
            metadata_available=metadata_available,
        )

        self.files[name].append(artifact)

        if not metadata_available:
            self.metadata[filename] = None
            return

        self.metadata[filename] = DistributionMetadata(
            filename=filename,
            name=name,
            version=version,
            metadata_version="2.4",
            requires_dist=dependencies,
            provides_extra=extras,
            dependencies_complete=dependencies_complete,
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


def _source_with_transitives() -> MemorySource:
    source = MemorySource()

    source.add(
        "app",
        dependencies=("shared>=1",),
    )
    source.add("shared")

    return source


def _source_with_platform_markers() -> MemorySource:
    source = MemorySource()

    source.add(
        "app",
        dependencies=(
            "shared>=1",
            'colorama; sys_platform == "win32"',
            'linuxhelper; sys_platform == "linux"',
        ),
    )
    source.add("shared")
    source.add("colorama")
    source.add("linuxhelper")

    return source


def _install_fake_source(
    monkeypatch: pytest.MonkeyPatch,
    source: MemorySource,
) -> None:
    monkeypatch.setattr(cli, "PyPIClient", lambda: source)
    monkeypatch.setattr(mcp_server, "PyPIClient", lambda: source)


def _manifest_file(
    tmp_path: Path,
    contents: str = "app\n",
) -> Path:
    path = tmp_path / "requirements.txt"
    path.write_text(contents, encoding="utf-8")
    return path


@pytest.mark.asyncio
async def test_manifest_workflow_resolves_transitives() -> None:
    source = _source_with_transitives()
    manifest = parse_requirements("app\n")

    result = await resolve_manifest(
        manifest,
        WINDOWS,
        source,
    )

    assert result.analysis_mode == "transitive"
    assert result.manifest_complete is True
    assert result.requirements_found == 1
    assert result.resolution.status is TargetResolutionStatus.SOLVED
    assert result.resolution.versions == {
        "app": "1.0",
        "shared": "1.0",
    }
    assert result.resolution.edges == (("app", "shared"),)
    assert "runtime" in result.evidence_scope


@pytest.mark.asyncio
async def test_incomplete_manifest_is_rejected_without_network() -> None:
    source = _source_with_transitives()
    manifest = parse_requirements("app\n-e .\n")

    with pytest.raises(
        ResolvedManifestInputError,
        match="complete manifest",
    ):
        await resolve_manifest(manifest, WINDOWS, source)

    assert source.project_requests == 0


@pytest.mark.asyncio
async def test_incomplete_comparison_is_rejected_without_network() -> None:
    source = _source_with_platform_markers()
    manifest = parse_requirements("app\n--extra-index-url https://example.com/simple\n")

    with pytest.raises(ResolvedManifestInputError):
        await compare_resolved_manifest(
            manifest,
            WINDOWS,
            LINUX,
            source,
        )

    assert source.project_requests == 0


@pytest.mark.asyncio
async def test_project_python_constraint_blocks_target() -> None:
    source = _source_with_transitives()

    manifest = parse_pyproject(
        "[project]\n"
        'name = "example"\n'
        'version = "1.0"\n'
        'requires-python = ">=3.12"\n'
        'dependencies = ["app"]\n'
    )

    result = await resolve_manifest(
        manifest,
        WINDOWS,
        source,
    )

    assert result.resolution.status is TargetResolutionStatus.CONFLICT
    assert "Requires-Python" in result.resolution.causes[0]
    assert source.project_requests == 0


@pytest.mark.asyncio
async def test_project_python_constraint_in_comparison() -> None:
    source = _source_with_transitives()

    manifest = parse_pyproject(
        "[project]\n"
        'name = "example"\n'
        'version = "1.0"\n'
        'requires-python = ">=3.12"\n'
        'dependencies = ["app"]\n'
    )

    linux_python_312 = TargetEnvironment(
        python_version="3.12",
        platform="manylinux_2_17_aarch64",
    )

    result = await compare_resolved_manifest(
        manifest,
        WINDOWS,
        linux_python_312,
        source,
    )

    assert result.comparison.outcome.value == "improvement"
    assert result.comparison.from_resolution.status.value == "conflict"
    assert result.comparison.to_resolution.status.value == "solved"


@pytest.mark.asyncio
async def test_comparison_explains_platform_dependencies() -> None:
    source = _source_with_platform_markers()
    manifest = parse_requirements("app\n")

    result = await compare_resolved_manifest(
        manifest,
        WINDOWS,
        LINUX,
        source,
    )

    assert result.comparison.outcome.value == "changed"

    changes = {change.name: change for change in result.comparison.package_changes}

    assert changes["colorama"].kind.value == "removed"
    assert changes["linuxhelper"].kind.value == "added"

    assert changes["colorama"].before_path == (
        "app",
        "colorama",
    )

    assert changes["linuxhelper"].after_path == (
        "app",
        "linuxhelper",
    )


@pytest.mark.asyncio
async def test_missing_metadata_is_not_a_success() -> None:
    source = MemorySource()
    source.add("app", metadata_available=False)

    result = await resolve_manifest(
        parse_requirements("app\n"),
        WINDOWS,
        source,
    )

    assert result.resolution.status is TargetResolutionStatus.INDETERMINATE


def test_cli_resolved_audit_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _source_with_transitives()
    _install_fake_source(monkeypatch, source)

    path = _manifest_file(tmp_path)

    exit_code = cli.main(
        [
            "audit",
            str(path),
            "--python",
            "3.11",
            "--platform",
            "win_amd64",
            "--resolve",
            "--json",
        ]
    )

    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert exit_code == 0
    assert payload["analysis_mode"] == "transitive"
    assert payload["resolution"]["status"] == "solved"

    versions = {
        package["name"]: package["version"] for package in payload["resolution"]["selected"]
    }

    assert versions == {
        "app": "1.0",
        "shared": "1.0",
    }
    assert source.metadata_requests > 0


def test_cli_without_resolve_preserves_direct_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _source_with_transitives()
    _install_fake_source(monkeypatch, source)

    path = _manifest_file(tmp_path)

    exit_code = cli.main(
        [
            "audit",
            str(path),
            "--python",
            "3.11",
            "--platform",
            "win_amd64",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["severity"] == "pass"
    assert "resolution" not in payload
    assert "analysis_mode" not in payload
    assert source.metadata_requests == 0


def test_cli_resolved_compare_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _source_with_platform_markers()
    _install_fake_source(monkeypatch, source)

    path = _manifest_file(tmp_path)

    exit_code = cli.main(
        [
            "compare",
            str(path),
            "--from-python",
            "3.11",
            "--from-platform",
            "win_amd64",
            "--to-python",
            "3.11",
            "--to-platform",
            "manylinux_2_17_aarch64",
            "--resolve",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["analysis_mode"] == "transitive"
    assert payload["comparison"]["outcome"] == "changed"
    assert payload["comparison"]["from_graph"] is not None
    assert payload["comparison"]["to_graph"] is not None


def test_cli_resolved_audit_human_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _source_with_transitives()
    _install_fake_source(monkeypatch, source)

    path = _manifest_file(tmp_path)

    exit_code = cli.main(
        [
            "audit",
            str(path),
            "--python",
            "3.11",
            "--platform",
            "win_amd64",
            "--resolve",
            "--verbosity",
            "all",
        ]
    )

    output = capsys.readouterr().out

    assert exit_code == 0
    assert "Transitive dependency resolution" in output
    assert "app==1.0" in output
    assert "shared==1.0" in output
    assert "runtime" in output


def test_cli_strict_source_build_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = MemorySource()
    source.add("app", source_build=True)
    _install_fake_source(monkeypatch, source)

    path = _manifest_file(tmp_path)

    base_args = [
        "audit",
        str(path),
        "--python",
        "3.11",
        "--platform",
        "win_amd64",
        "--resolve",
    ]

    assert cli.main(base_args) == 0

    capsys.readouterr()

    assert cli.main([*base_args, "--strict"]) == 1
    assert "source build required" in capsys.readouterr().out


def test_cli_conflict_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = MemorySource()
    source.add("app", dependencies=("missing>=1",))
    _install_fake_source(monkeypatch, source)

    path = _manifest_file(tmp_path)

    exit_code = cli.main(
        [
            "audit",
            str(path),
            "--python",
            "3.11",
            "--platform",
            "win_amd64",
            "--resolve",
        ]
    )

    assert exit_code == 1
    assert "CONFLICT" in capsys.readouterr().out


def test_cli_indeterminate_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = MemorySource()
    source.add("app", metadata_available=False)
    _install_fake_source(monkeypatch, source)

    path = _manifest_file(tmp_path)

    exit_code = cli.main(
        [
            "audit",
            str(path),
            "--python",
            "3.11",
            "--platform",
            "win_amd64",
            "--resolve",
        ]
    )

    assert exit_code == 2
    assert "INDETERMINATE" in capsys.readouterr().out


def test_cli_rejects_incomplete_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _source_with_transitives()
    _install_fake_source(monkeypatch, source)

    path = _manifest_file(
        tmp_path,
        "app\n-e .\n",
    )

    exit_code = cli.main(
        [
            "audit",
            str(path),
            "--python",
            "3.11",
            "--platform",
            "win_amd64",
            "--resolve",
        ]
    )

    captured = capsys.readouterr()

    assert exit_code == 2
    assert "complete manifest" in captured.err
    assert source.project_requests == 0


def test_cli_rejects_unused_concurrency_setting(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = _manifest_file(tmp_path)

    exit_code = cli.main(
        [
            "audit",
            str(path),
            "--python",
            "3.11",
            "--platform",
            "win_amd64",
            "--resolve",
            "--concurrency",
            "4",
        ]
    )

    assert exit_code == 2
    assert "--concurrency" in capsys.readouterr().err


def test_cli_check_has_no_resolve_flag() -> None:
    parser = cli.build_parser()

    with pytest.raises(SystemExit) as exc:
        parser.parse_args(
            [
                "check",
                "app",
                "--python",
                "3.11",
                "--platform",
                "win_amd64",
                "--resolve",
            ]
        )

    assert exc.value.code == 2


@pytest.mark.asyncio
async def test_mcp_retains_three_tools_and_adds_optional_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _source_with_transitives()
    _install_fake_source(monkeypatch, source)

    async with Client(mcp_server.mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    assert set(tools) == {
        "check_package",
        "audit_manifest",
        "compare_targets",
    }

    for name in ("audit_manifest", "compare_targets"):
        properties = tools[name].input_schema["properties"]

        assert "resolve_transitive" in properties
        assert tools[name].output_schema is not None


@pytest.mark.asyncio
async def test_mcp_direct_mode_keeps_top_level_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _source_with_transitives()
    _install_fake_source(monkeypatch, source)

    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool(
            "audit_manifest",
            {
                "manifest_text": "app\n",
                "target": WINDOWS.model_dump(mode="json"),
            },
        )

    assert not result.is_error
    assert result.structured_content is not None

    content = result.structured_content

    assert content["severity"] == "pass"
    assert "result" not in content
    assert "analysis_mode" not in content
    assert source.metadata_requests == 0


@pytest.mark.asyncio
async def test_mcp_resolved_audit_returns_structured_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _source_with_transitives()
    _install_fake_source(monkeypatch, source)

    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool(
            "audit_manifest",
            {
                "manifest_text": "app\n",
                "target": WINDOWS.model_dump(mode="json"),
                "resolve_transitive": True,
            },
        )

    assert not result.is_error
    assert result.structured_content is not None

    content = result.structured_content

    assert content["analysis_mode"] == "transitive"
    assert content["resolution"]["status"] == "solved"
    assert "result" not in content
    assert len(content["resolution"]["selected"]) == 2


@pytest.mark.asyncio
async def test_mcp_resolved_compare_reports_graph_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _source_with_platform_markers()
    _install_fake_source(monkeypatch, source)

    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool(
            "compare_targets",
            {
                "manifest_text": "app\n",
                "from_target": WINDOWS.model_dump(mode="json"),
                "to_target": LINUX.model_dump(mode="json"),
                "resolve_transitive": True,
            },
        )

    assert not result.is_error
    assert result.structured_content is not None

    comparison = result.structured_content["comparison"]

    assert comparison["outcome"] == "changed"

    changed_names = {change["name"] for change in comparison["package_changes"]}

    assert "colorama" in changed_names
    assert "linuxhelper" in changed_names


@pytest.mark.asyncio
async def test_mcp_incomplete_manifest_is_tool_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _source_with_transitives()
    _install_fake_source(monkeypatch, source)

    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool(
            "audit_manifest",
            {
                "manifest_text": "app\n-e .\n",
                "target": WINDOWS.model_dump(mode="json"),
                "resolve_transitive": True,
            },
        )

    assert result.is_error
    assert source.project_requests == 0


@pytest.mark.asyncio
async def test_mcp_custom_concurrency_is_rejected_in_resolved_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _source_with_transitives()
    _install_fake_source(monkeypatch, source)

    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool(
            "audit_manifest",
            {
                "manifest_text": "app\n",
                "target": WINDOWS.model_dump(mode="json"),
                "resolve_transitive": True,
                "max_concurrency": 4,
            },
        )

    assert result.is_error
    assert source.project_requests == 0

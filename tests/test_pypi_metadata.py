from __future__ import annotations

import asyncio
import hashlib
import time

import httpx
import pytest

import compatag.pypi as pypi_module
from compatag.distributions import DistributionFile, DistributionKind
from compatag.pypi import PyPIClient, PyPIRequestError, PyPIResponseError

_SIMPLE_JSON = "application/vnd.pypi.simple.v1+json"

_WHEEL_FILENAME = "demo-1.0-py3-none-any.whl"
_WHEEL_URL = f"https://files.pythonhosted.org/packages/{_WHEEL_FILENAME}"
_METADATA_URL = f"{_WHEEL_URL}.metadata"

_METADATA = (
    b"Metadata-Version: 2.4\n"
    b"Name: demo\n"
    b"Version: 1.0\n"
    b"Requires-Python: >=3.11\n"
    b"Requires-Dist: httpx>=0.28\n"
    b"Requires-Dist: rich>=13; extra == 'cli'\n"
    b"Provides-Extra: cli\n\n"
)

_DIGEST = hashlib.sha256(_METADATA).hexdigest()
_UNSET = object()


def _listing(
    *,
    core: object = _UNSET,
    legacy: object = _UNSET,
) -> httpx.Response:
    wheel: dict[str, object] = {
        "filename": _WHEEL_FILENAME,
        "url": f"{_WHEEL_URL}#sha256=artifact-digest",
        "hashes": {"sha256": "artifact-digest"},
    }

    if core is not _UNSET:
        wheel["core-metadata"] = core

    if legacy is not _UNSET:
        wheel["dist-info-metadata"] = legacy

    return httpx.Response(
        200,
        json={
            "name": "demo",
            "meta": {"api-version": "1.4"},
            "versions": ["1.0"],
            "files": [wheel],
        },
        headers={"Content-Type": _SIMPLE_JSON},
    )


def _wheel(
    *,
    metadata_hash: str | None = None,
    available: bool | None = True,
) -> DistributionFile:
    return DistributionFile(
        filename=_WHEEL_FILENAME,
        url=f"{_WHEEL_URL}#sha256=artifact-digest",
        version="1.0",
        kind=DistributionKind.WHEEL,
        hashes={"sha256": "artifact-digest"},
        metadata_available=available,
        metadata_hashes=({"sha256": metadata_hash} if metadata_hash is not None else {}),
    )


def _metadata_response(
    contents: bytes = _METADATA,
) -> httpx.Response:
    return httpx.Response(
        200,
        content=contents,
    )


@pytest.mark.asyncio
async def test_simple_api_advertisement_and_verified_metadata_fetch() -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))

        if request.url.path == "/simple/demo/":
            return _listing(core={"sha256": _DIGEST})

        assert str(request.url) == _METADATA_URL
        assert request.headers["Accept"] == "application/octet-stream"

        return _metadata_response()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            distribution = (await client.get_project("demo")).files[0]

            assert distribution.metadata_available is True
            assert distribution.metadata_hashes == {"sha256": _DIGEST}

            result = await client.get_distribution_metadata(distribution)

    assert result is not None
    assert result.filename == _WHEEL_FILENAME
    assert result.name == "demo"
    assert result.version == "1.0"
    assert result.hash_verified is True
    assert result.dependencies_complete is True
    assert len(result.requires_dist) == 2
    assert result.provides_extra == ("cli",)

    assert requests == [
        "https://pypi.org/simple/demo/",
        _METADATA_URL,
    ]


@pytest.mark.asyncio
async def test_legacy_metadata_advertisement_is_supported() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/simple/demo/":
            return _listing(legacy={"sha256": _DIGEST})

        return _metadata_response()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            wheel = (await client.get_project("demo")).files[0]
            result = await client.get_distribution_metadata(wheel)

    assert wheel.metadata_hashes == {"sha256": _DIGEST}
    assert result is not None
    assert result.hash_verified is True


@pytest.mark.asyncio
async def test_core_metadata_takes_precedence_over_legacy_alias() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/simple/demo/":
            return _listing(core=True, legacy=False)

        return _metadata_response()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            wheel = (await client.get_project("demo")).files[0]
            result = await client.get_distribution_metadata(wheel)

    assert wheel.metadata_available is True
    assert result is not None
    assert result.hash_verified is False


@pytest.mark.asyncio
async def test_empty_core_metadata_hash_object_still_advertises_metadata() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/simple/demo/":
            return _listing(core={})

        return _metadata_response()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            wheel = (await client.get_project("demo")).files[0]
            result = await client.get_distribution_metadata(wheel)

    assert wheel.metadata_available is True
    assert wheel.metadata_hashes == {}
    assert result is not None
    assert result.hash_verified is False


@pytest.mark.asyncio
@pytest.mark.parametrize("advertised", [_UNSET, False])
async def test_unadvertised_metadata_does_not_make_a_request(
    advertised: object,
) -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return _listing(core=advertised)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            wheel = (await client.get_project("demo")).files[0]

            assert await client.get_distribution_metadata(wheel) is None

    assert requests == ["https://pypi.org/simple/demo/"]


@pytest.mark.asyncio
async def test_wrong_metadata_hash_is_rejected() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _metadata_response()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            with pytest.raises(
                PyPIResponseError,
                match="hash mismatch",
            ):
                await client.get_distribution_metadata(_wheel(metadata_hash="0" * 64))

    assert calls == 1


@pytest.mark.asyncio
async def test_unknown_hash_algorithm_is_rejected() -> None:
    wheel = _wheel().model_copy(update={"metadata_hashes": {"sha512": "abc"}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: _metadata_response())
    ) as http:
        async with PyPIClient(http_client=http) as client:
            with pytest.raises(
                PyPIResponseError,
                match="unsupported metadata hash algorithm",
            ):
                await client.get_distribution_metadata(wheel)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,exc_type,expected",
    [
        (404, PyPIResponseError, "not found"),
        (503, PyPIRequestError, "HTTP 503"),
    ],
)
async def test_metadata_http_failures(
    status: int,
    exc_type: type[Exception],
    expected: str,
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(status))
    ) as http:
        async with PyPIClient(http_client=http) as client:
            with pytest.raises(exc_type, match=expected):
                await client.get_distribution_metadata(_wheel())


@pytest.mark.asyncio
async def test_metadata_connection_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            "network down",
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            with pytest.raises(
                PyPIRequestError,
                match="failed to retrieve metadata",
            ):
                await client.get_distribution_metadata(_wheel())


@pytest.mark.asyncio
async def test_malformed_metadata_is_rejected() -> None:
    contents = b"not valid email metadata\n\n"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: _metadata_response(contents))
    ) as http:
        async with PyPIClient(http_client=http) as client:
            with pytest.raises(PyPIResponseError):
                await client.get_distribution_metadata(_wheel())


@pytest.mark.asyncio
async def test_mismatched_project_name_is_rejected() -> None:
    contents = _METADATA.replace(
        b"Name: demo",
        b"Name: other",
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: _metadata_response(contents))
    ) as http:
        async with PyPIClient(http_client=http) as client:
            with pytest.raises(
                PyPIResponseError,
                match="does not match",
            ):
                await client.get_distribution_metadata(_wheel())


@pytest.mark.asyncio
async def test_declared_size_limit_is_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pypi_module,
        "PYPI_MAX_METADATA_BYTES",
        64,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"small",
            headers={"Content-Length": "1000"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            with pytest.raises(
                PyPIResponseError,
                match="response limit",
            ):
                await client.get_distribution_metadata(_wheel())


class _ChunkedStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"x" * 40
        yield b"y" * 40


@pytest.mark.asyncio
async def test_streamed_size_limit_is_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pypi_module,
        "PYPI_MAX_METADATA_BYTES",
        64,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=_ChunkedStream(),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            with pytest.raises(
                PyPIResponseError,
                match="response limit",
            ):
                await client.get_distribution_metadata(_wheel())


@pytest.mark.asyncio
async def test_successful_metadata_lookup_is_cached() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _metadata_response()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            first = await client.get_distribution_metadata(_wheel())
            second = await client.get_distribution_metadata(_wheel())

    assert calls == 1
    assert first == second


@pytest.mark.asyncio
async def test_concurrent_metadata_requests_share_one_fetch() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return _metadata_response()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            first, second = await asyncio.gather(
                client.get_distribution_metadata(_wheel()),
                client.get_distribution_metadata(_wheel()),
            )

    assert calls == 1
    assert first == second


@pytest.mark.asyncio
async def test_metadata_cache_expires() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _metadata_response()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            await client.get_distribution_metadata(_wheel())

            key, entry = next(iter(client._metadata_cache.items()))

            client._metadata_cache[key] = pypi_module._CachedMetadata(
                metadata=entry.metadata,
                expires_at=time.monotonic() - 1,
            )

            await client.get_distribution_metadata(_wheel())

    assert calls == 2


@pytest.mark.asyncio
async def test_failure_is_not_cached() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1

        if calls == 1:
            return httpx.Response(503)

        return _metadata_response()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            with pytest.raises(PyPIRequestError):
                await client.get_distribution_metadata(_wheel())

            result = await client.get_distribution_metadata(_wheel())

    assert calls == 2
    assert result is not None
    assert result.name == "demo"


@pytest.mark.asyncio
async def test_cache_is_scoped_to_advertised_hash() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _metadata_response()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            await client.get_distribution_metadata(_wheel(metadata_hash=_DIGEST))

            with pytest.raises(
                PyPIResponseError,
                match="hash mismatch",
            ):
                await client.get_distribution_metadata(_wheel(metadata_hash="0" * 64))

    assert calls == 2


@pytest.mark.asyncio
async def test_cancelling_one_waiter_does_not_cancel_shared_fetch() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1

        entered.set()
        await release.wait()

        return _metadata_response()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            first = asyncio.create_task(client.get_distribution_metadata(_wheel()))

            await entered.wait()

            second = asyncio.create_task(client.get_distribution_metadata(_wheel()))

            await asyncio.sleep(0)

            first.cancel()

            with pytest.raises(asyncio.CancelledError):
                await first

            release.set()
            result = await second

    assert calls == 1
    assert result is not None
    assert result.name == "demo"


@pytest.mark.asyncio
async def test_close_cancels_pending_metadata_fetch() -> None:
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        entered.set()

        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = PyPIClient(http_client=http)

        lookup = asyncio.create_task(client.get_distribution_metadata(_wheel()))

        await entered.wait()

        await client.aclose()

        with pytest.raises(asyncio.CancelledError):
            await lookup

    assert cancelled.is_set()
    assert not client._inflight_metadata


@pytest.mark.asyncio
async def test_non_https_metadata_url_is_rejected_without_request() -> None:
    wheel = _wheel().model_copy(update={"url": "http://example.test/demo.whl"})

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no HTTP request expected")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            with pytest.raises(
                PyPIResponseError,
                match="valid HTTPS",
            ):
                await client.get_distribution_metadata(wheel)


@pytest.mark.asyncio
async def test_metadata_url_preserves_query_and_removes_fragment() -> None:
    wheel = _wheel().model_copy(update={"url": f"{_WHEEL_URL}?token=xyz#sha256=artifact-digest"})

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return _metadata_response()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async with PyPIClient(http_client=http) as client:
            await client.get_distribution_metadata(wheel)

    assert seen == [f"{_METADATA_URL}?token=xyz"]

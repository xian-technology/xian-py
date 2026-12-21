"""Response-size caps against a real loopback HTTP server.

A hostile node or paid API must not make the SDK buffer an unbounded body:
JSON-RPC/HTTP bodies stop at ``MAX_RESPONSE_BYTES`` and 402 challenges at
``MAX_X402_CHALLENGE_BYTES``, whether or not the server declares a length.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from aiohttp import web

from xian_py import (
    MAX_RESPONSE_BYTES,
    MAX_X402_CHALLENGE_BYTES,
    ResponseTooLargeError,
    TransportError,
    Wallet,
    XianAsync,
    XianClientConfig,
)
from xian_py.config import TransportConfig
from xian_py.transaction import get_status_async, request_json_async

_CHUNK = b" " * 65536
_WRITTEN = web.AppKey("written", list)


def _json_padded_to(size: int) -> bytes:
    """A valid JSON object of exactly ``size`` bytes."""
    head = b'{"result":{"pad":"'
    tail = b'"}}'
    return head + b"x" * (size - len(head) - len(tail)) + tail


async def _stream(request: web.Request, total: int, status: int = 200) -> web.StreamResponse:
    """Send ``total`` bytes chunked, with no Content-Length; record what was written."""
    response = web.StreamResponse(status=status)
    response.content_type = "application/json"
    response.enable_chunked_encoding()
    await response.prepare(request)
    written = 0
    try:
        while written < total:
            await response.write(_CHUNK)
            written += len(_CHUNK)
    except (ConnectionError, RuntimeError):
        pass  # the client hung up: reset, broken pipe or a closed transport
    finally:
        request.app[_WRITTEN].append(written)
    return response


def _routes() -> web.Application:
    app = web.Application()
    app[_WRITTEN] = []

    async def exact(request: web.Request) -> web.Response:
        size = int(request.query["size"])
        return web.Response(body=_json_padded_to(size), content_type="application/json")

    async def chunked_json(request: web.Request) -> web.StreamResponse:
        body = json.dumps({"result": {"ok": True}}).encode()
        response = web.StreamResponse()
        response.content_type = "application/json"
        response.enable_chunked_encoding()
        await response.prepare(request)
        for index in range(0, len(body), 4):
            await response.write(body[index : index + 4])
        return response

    async def endless(request: web.Request) -> web.StreamResponse:
        return await _stream(request, 256 * 1024 * 1024)

    async def challenge(request: web.Request) -> web.Response:
        size = int(request.query["size"])
        return web.Response(status=402, body=_json_padded_to(size))

    async def endless_challenge(request: web.Request) -> web.StreamResponse:
        return await _stream(request, 256 * 1024 * 1024, status=402)

    app.router.add_get("/exact", exact)
    app.router.add_get("/status", chunked_json)
    app.router.add_get("/endless", endless)
    app.router.add_get("/challenge", challenge)
    app.router.add_get("/endless-challenge", endless_challenge)
    return app


async def _with_server(scenario):
    app = _routes()
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        port = runner.addresses[0][1]
        return await scenario(f"http://127.0.0.1:{port}"), app[_WRITTEN]
    finally:
        await runner.cleanup()


def _run(scenario):
    return asyncio.run(_with_server(scenario))


def test_limits_are_the_documented_defaults() -> None:
    assert MAX_RESPONSE_BYTES == 32 * 1024 * 1024
    assert MAX_X402_CHALLENGE_BYTES == 64 * 1024
    assert TransportConfig().max_response_bytes == MAX_RESPONSE_BYTES
    assert issubclass(ResponseTooLargeError, TransportError)


def test_a_body_at_the_limit_is_read() -> None:
    async def scenario(url):
        return await request_json_async("GET", f"{url}/exact?size={MAX_RESPONSE_BYTES}")

    payload, _ = _run(scenario)

    assert len(payload["result"]["pad"]) > MAX_RESPONSE_BYTES - 32


def test_a_declared_length_over_the_limit_is_refused() -> None:
    async def scenario(url):
        return await request_json_async("GET", f"{url}/exact?size={MAX_RESPONSE_BYTES + 1}")

    with pytest.raises(ResponseTooLargeError, match="33554432-byte limit") as caught:
        _run(scenario)

    assert caught.value.details["limit"] == MAX_RESPONSE_BYTES


def test_a_chunked_body_without_length_is_read() -> None:
    async def scenario(url):
        return await get_status_async(url)

    payload, _ = _run(scenario)

    assert payload == {"result": {"ok": True}}


def test_an_endless_chunked_body_stops_at_the_limit() -> None:
    async def scenario(url):
        return await asyncio.wait_for(request_json_async("GET", f"{url}/endless"), 20)

    with pytest.raises(ResponseTooLargeError):
        _run(scenario)


def test_the_stream_is_abandoned_once_the_limit_is_passed() -> None:
    written: list[int] = []

    async def scenario(url):
        try:
            await request_json_async("GET", f"{url}/endless", max_response_bytes=65536)
        except ResponseTooLargeError:
            await asyncio.sleep(0.5)
        return None

    _, written = _run(scenario)

    # The server could push 256 MiB; the client hangs up after one or two chunks.
    assert written and written[0] < 64 * 1024 * 1024


def test_the_client_config_limit_applies_to_rpc_reads() -> None:
    config = XianClientConfig(transport=TransportConfig(max_response_bytes=1024))

    async def scenario(url):
        async with XianAsync(url, chain_id="xian-local-1", wallet=Wallet(), config=config) as c:
            return await c.get_tx("AA" * 32)

    with pytest.raises(ResponseTooLargeError, match="1024-byte limit"):
        _run_with_route_alias(scenario)


def _run_with_route_alias(scenario):
    """Serve ``/tx`` as an oversized body so a client read hits the limit."""

    async def run():
        app = web.Application()

        async def tx(request: web.Request) -> web.Response:
            return web.Response(body=_json_padded_to(4096), content_type="application/json")

        app.router.add_get("/tx", tx)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        try:
            return await scenario(f"http://127.0.0.1:{runner.addresses[0][1]}")
        finally:
            await runner.cleanup()

    return asyncio.run(run())


_EXPECTED = {
    "chain_id": "xian-local-1",
    "asset": "currency",
    "settlement_contract": "con_x402_settlement",
    "max_amount": "0.001",
}


@pytest.mark.parametrize(
    "path",
    [f"/challenge?size={MAX_X402_CHALLENGE_BYTES + 1}", "/endless-challenge"],
)
def test_an_oversized_402_challenge_is_refused_before_signing(path: str) -> None:
    from xian_py import x402_request

    async def scenario(url):
        return await asyncio.wait_for(
            x402_request("GET", f"{url}{path}", wallet=Wallet(), **_EXPECTED), 20
        )

    with pytest.raises(ResponseTooLargeError, match="65536-byte limit"):
        _run(scenario)


def test_an_oversized_x402_resource_is_refused() -> None:
    from xian_py import x402_request

    async def scenario(url):
        return await x402_request(
            "GET", f"{url}/endless", wallet=Wallet(), max_response_bytes=4096, **_EXPECTED
        )

    with pytest.raises(ResponseTooLargeError, match="4096-byte limit"):
        _run(scenario)

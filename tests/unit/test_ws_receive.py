"""Pins how both node WebSocket readers (live events and projectors) read a frame."""

import asyncio
import base64
import json
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from xian_py._async_helpers import receive_ws_json
from xian_py.config import TransportConfig, WatcherConfig, XianClientConfig
from xian_py.exception import TransportError
from xian_py.projectors import EventProjector, EventSource
from xian_py.xian_async import XianAsync

TEXT, BINARY, ERROR = aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY, aiohttp.WSMsgType.ERROR


class _Socket:
    def __init__(self, *frames, error=None):
        self.frames = [SimpleNamespace(type=kind, data=data) for kind, data in frames]
        self.error = error

    async def receive(self):
        return self.frames.pop(0)

    def exception(self):
        return self.error


def test_returns_the_first_json_object_and_skips_everything_else():
    socket = _Socket(
        (TEXT, "not json"), (TEXT, "[1]"), (BINARY, b"{}"), (TEXT, '{"id": 7}'), (TEXT, "{}")
    )
    assert asyncio.run(receive_ws_json(socket)) == {"id": 7}
    assert len(socket.frames) == 1


def test_a_socket_error_carries_its_cause():
    cause = ConnectionResetError("reset")
    with pytest.raises(TransportError, match="Node WebSocket error") as raised:
        asyncio.run(receive_ws_json(_Socket((ERROR, None), error=cause)))
    assert raised.value.ex is cause


@pytest.mark.parametrize(
    "kind",
    [aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED],
)
def test_a_closing_socket_ends_the_read(kind):
    with pytest.raises(TransportError, match="Node WebSocket closed"):
        asyncio.run(receive_ws_json(_Socket((kind, None))))


@pytest.mark.parametrize("mode", ["auto", "websocket", "live"])
def test_silent_subscription_cannot_block_delivery_forever(mode):
    subscriptions = []
    reads = []

    async def node(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        subscription = await socket.receive_json()
        subscriptions.append(subscription)
        # A proxy can accept a WebSocket and never answer the first request.
        if len(subscriptions) > 1:
            await socket.send_json({"id": subscription["id"], "result": {}})
            if mode == "live":
                receipt = {"events": [{"contract": "currency", "event": "Transfer"}]}
                data = base64.b64encode(json.dumps(receipt).encode()).decode()
                tx = {"height": "7", "index": 0, "tx": "AQ==", "result": {"code": 0, "data": data}}
                event = {"type": "xian/event/Tx", "value": {"TxResult": tx}}
                await socket.send_json({"id": subscription["id"], "result": {"data": event}})
        await socket.receive()
        return socket

    async def indexed(request):
        reads.append(json.loads(request.query["path"]))
        rows = [{"id": 11, "block_height": 7, "contract": "currency", "event": "Transfer"}]
        value = base64.b64encode(json.dumps(rows).encode()).decode()
        return web.json_response({"result": {"response": {"value": value, "info": "list"}}})

    async def first_event():
        app = web.Application()
        app.router.add_get("/websocket", node)
        app.router.add_post("/abci_query", indexed)
        config = XianClientConfig(
            transport=TransportConfig(read_timeout_seconds=0.1),
            watcher=WatcherConfig(
                mode="auto" if mode == "live" else mode, poll_interval_seconds=0.01
            ),
        )
        async with (
            TestServer(app) as server,
            XianAsync(str(server.make_url("")), "chain", config=config) as client,
        ):
            events = (
                client.watch_live_events("currency", "Transfer")
                if mode == "live"
                else client.watch_events("currency", "Transfer", after_id=10)
            )
            try:
                return await anext(events)
            finally:
                await events.aclose()

    assert asyncio.run(asyncio.wait_for(first_event(), 2)).block_height == 7
    assert len(subscriptions) == (1 if mode == "auto" else 2)
    assert subscriptions[-1] == subscriptions[0]
    assert reads == ([] if mode == "live" else ["/events/currency/Transfer/limit=100/after_id=10"])


def test_projector_reestablishes_wakeups_after_a_silent_subscription():
    subscriptions = []

    async def scenario():
        retried = asyncio.Event()

        async def node(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            subscriptions.append(await socket.receive_json())
            if len(subscriptions) == 2:
                retried.set()
            await socket.receive()
            return socket

        async def empty_index(request):
            return web.json_response({"result": {"response": {"value": "W10=", "info": "list"}}})

        app = web.Application()
        app.router.add_get("/websocket", node)
        app.router.add_post("/abci_query", empty_index)
        async with (
            TestServer(app) as server,
            XianAsync(
                str(server.make_url("")), "chain", timeout=aiohttp.ClientTimeout(sock_read=0.1)
            ) as client,
        ):
            projector = EventProjector(
                client=client,
                event_sources=[EventSource("currency", "Transfer")],
                get_cursor=lambda _: 10,
                apply_event=lambda *_: True,
                poll_interval_seconds=0.01,
            )
            task = asyncio.create_task(projector.run_forever())
            try:
                await asyncio.wait_for(retried.wait(), 2)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

    asyncio.run(scenario())
    assert subscriptions == [subscriptions[0]] * 2


def test_a_large_transaction_does_not_cut_off_the_live_events():
    receipt = {"events": [{"contract": "currency", "event": "Transfer", "data": {"amount": 1}}]}
    result = {"code": 0, "data": base64.b64encode(json.dumps(receipt).encode()).decode()}
    value = {"TxResult": {"height": "7", "index": 0, "tx": "A" * 5 * 2**20, "result": result}}

    async def node(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        subscription = (await socket.receive_json())["id"]
        await socket.send_json({"id": subscription, "result": {}})
        event = {"type": "xian/event/Tx", "value": value}
        await socket.send_json({"id": subscription, "result": {"data": event}})
        await socket.receive()
        return socket

    async def first_event():
        app = web.Application()
        app.router.add_get("/websocket", node)
        async with (
            TestServer(app) as server,
            XianAsync(str(server.make_url("")), "chain") as client,
        ):
            async for event in client.watch_live_events("currency", "Transfer"):
                return event.block_height

    assert asyncio.run(asyncio.wait_for(first_event(), 5)) == 7

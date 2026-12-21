"""Pins how both node WebSocket readers (live events and projectors) read a frame."""

import asyncio
from types import SimpleNamespace

import aiohttp
import pytest

from xian_py._async_helpers import receive_ws_json
from xian_py.exception import TransportError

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

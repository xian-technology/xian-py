"""A fake aiohttp response body for tests that stub the HTTP session."""

from __future__ import annotations

import json


class _Stream:
    def __init__(self, body: bytes):
        self.body = body

    async def iter_chunked(self, size: int):
        for index in range(0, len(self.body), size):
            yield self.body[index : index + size]


class FakeJsonBody:
    """Serve ``self.payload`` as the JSON body, the way the SDK reads aiohttp responses."""

    url = "http://fake-node/"
    content_length = None

    @property
    def content(self) -> _Stream:
        return _Stream(json.dumps(self.payload).encode())

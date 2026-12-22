# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A refused publish body is not kept while the cap discards it.

After a 413, `BodySizeLimitMiddleware` reads the rest of the body only to throw
it away, one message at a time, so a refused request holds at most one message
however much the client sends (the middleware's memory promise). The middleware
unit tests pin that for the middleware alone. These rows drive the real app,
whose stack puts notification-common's access-log layer outside the cap: while
access records are on, that layer copies each body chunk an inner layer reads,
for an operation with a params extractor, which both publish routes have.

The promise therefore also needs that layer to release a refused request's
copy once the request is refused (notification-common b.tyj, in 8.0.0), rather
than when the request ends. The records-on row pins that.

Each chunk is a distinct bytes object (a bytes object cannot be weakly
referenced), so at each read the receive asks the garbage collector what else
still refers to the chunk the previous read handed out. A third row keeps every
chunk itself, so the check is shown to see a chunk that is held.
"""

import gc
import inspect

import pytest
from notification_common.config.common_settings import common_settings

from app.config.settings import settings
from app.rest.rest_server import rest_server

REQUEST_PATH = "/api/v1beta/events"

# Enough reads that each chunk but the last is checked at a later read.
CHUNK_COUNT = 5
CHUNK_BYTES = 64


class ChunkedReceive:
    """An ASGI receive handing out a body in distinct chunks.

    At each read it records any chunk handed out by the previous read that
    something other than this receive still refers to. The discard drops a
    chunk before it reads the next, so a referrer left at that point is
    holding the body.
    """

    def __init__(self) -> None:
        self.chunks = [
            f"chunk-{index}-".encode().ljust(CHUNK_BYTES, b"x")
            for index in range(CHUNK_COUNT)
        ]
        self.reads = 0
        self.retained: list[tuple[int, list[str]]] = []

    async def __call__(self) -> dict:
        if self.reads:
            self._check(self.reads - 1)
        if self.reads == CHUNK_COUNT:
            return {"type": "http.disconnect"}
        index = self.reads
        self.reads += 1
        return {
            "type": "http.request",
            "body": self.chunks[index],
            "more_body": index < CHUNK_COUNT - 1,
        }

    def _check(self, index: int) -> None:
        referrers = [
            type(referrer).__name__
            for referrer in gc.get_referrers(self.chunks[index])
            if referrer is not self.chunks and not inspect.isframe(referrer)
        ]
        if referrers:
            self.retained.append((index, referrers))


def _oversize_scope() -> dict:
    """Return the scope of a publish that declares a body over the cap."""
    declared = str(settings.rest_max_request_bytes + 1).encode()
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": REQUEST_PATH,
        "raw_path": REQUEST_PATH.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", declared),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }


async def _discard_a_refused_body(
    mocker, access_records_on: bool, kept: list | None = None
) -> ChunkedReceive:
    """Send a refused publish through the real app and return its receive.

    Given `kept`, every chunk the app reads is also appended to it, as a layer
    that holds the body would.
    """
    mocker.patch.object(common_settings, "access_log_enabled", access_records_on)
    receive = ChunkedReceive()
    sent = []

    async def send(message) -> None:
        sent.append(message)

    async def keeping_receive() -> dict:
        message = await receive()
        kept.append(message.get("body"))
        return message

    app_receive = receive if kept is None else keeping_receive
    await rest_server(_oversize_scope(), app_receive, send)
    # Preconditions fail the test outright, so a broken setup is never read as
    # a result.
    if sent[0]["status"] != 413:
        pytest.fail("the request was not refused for its size")
    if receive.reads != CHUNK_COUNT:
        # A discard that stopped early would leave chunks unchecked, so the
        # release rows would pass without having looked.
        pytest.fail(f"the discard read {receive.reads} of {CHUNK_COUNT} chunks")
    return receive


@pytest.mark.asyncio
class TestDiscardOfARefusedBody:
    async def test_releases_each_chunk_with_access_records_off(self, mocker):
        receive = await _discard_a_refused_body(mocker, access_records_on=False)

        assert receive.retained == []

    async def test_reports_a_chunk_that_is_kept(self, mocker):
        # Keeps the release rows from passing because the check sees nothing.
        kept = []
        receive = await _discard_a_refused_body(
            mocker, access_records_on=True, kept=kept
        )

        assert [index for index, _ in receive.retained] == [0, 1, 2, 3]

    async def test_releases_each_chunk_with_access_records_on(self, mocker):
        receive = await _discard_a_refused_body(mocker, access_records_on=True)

        assert receive.retained == []

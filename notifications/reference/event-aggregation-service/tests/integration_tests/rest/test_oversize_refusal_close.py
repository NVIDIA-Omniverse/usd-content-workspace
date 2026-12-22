# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Socket-level tests of how the connection ends after an oversize refusal.

The other 413 tests drive the app through Starlette's TestClient, which hands
the body-size middleware the whole body in one message, so no body is ever
left unread on a socket there. These serve the real REST app with uvicorn on a
loopback socket instead, and behave like a client that is still sending: they
send the whole request, then read until the server closes the connection.

When the middleware completed the 413 without reading the rest of the body,
uvicorn closed the socket with that body still unread, and Linux answered with
a TCP RST that surfaced here as a ConnectionResetError or BrokenPipeError on the
send or the read. The middleware now discards the rest of the body before it
completes the response, so the client reads the whole JSON 413 and then a clean
end of stream. Every case stays within the discard's bounds -- at most twice
the cap, sent at once -- because past them a reset is still possible by design.

Both of uvicorn's HTTP/1.1 parsers are covered: httptools is what the service
runs, since notification-common sets no `http=`, and h11 is the pure-Python
fallback, which closes the same way. The lifespan is off, because the app's
default lifespan sleeps on shutdown and none of these requests needs it.
"""

import asyncio
import json
import socket
import threading
from typing import Callable, NamedTuple

import pytest
import uvicorn

from app.rest.rest_server import rest_server

# The root conftest's autouse fixtures freeze the clock for every test, and a
# frozen `time.monotonic` is also the event loop's clock, so uvicorn's shutdown
# poll and the discard's deadline would never fire. `real_asyncio` keeps the
# clock frozen for everything except event loops.
pytestmark = pytest.mark.freeze_time(real_asyncio=True)

LOOPBACK = "127.0.0.1"
REQUEST_PATH = "/api/v1beta/events"
HTTP_PARSERS = ["httptools", "h11"]

# Every socket operation, and the server's stop, is bounded, so a regression
# that leaves the connection open fails the test instead of hanging the suite.
SOCKET_TIMEOUT_SECONDS = 10.0
SERVER_STOP_SECONDS = 10.0

CHUNK_BYTES = 64 * 1024
RECV_BYTES = 64 * 1024


class Refusal(NamedTuple):
    """One oversize request: its framing, and its body size from the cap."""

    id: str
    chunked: bool
    size: Callable[[int], int]


# The cases the discard was measured against. The declared one byte over the
# cap is the common case; the declared and the chunked twice the cap sit at the
# discard's inclusive byte ceiling, which they must still be read to the end of.
# The chunked one is refused only after the counting branch has read up to the
# cap, so it is the case where the discard continues a count already started.
REFUSALS = [
    Refusal("declared-cap-plus-one", False, lambda cap: cap + 1),
    Refusal("declared-twice-the-cap", False, lambda cap: 2 * cap),
    Refusal("chunked-twice-the-cap", True, lambda cap: 2 * cap),
]
REFUSAL_IDS = [refusal.id for refusal in REFUSALS]


class Response(NamedTuple):
    """The status and the JSON body a client read before the server closed."""

    status: int
    payload: dict


@pytest.fixture(params=HTTP_PARSERS)
def server_port(request):
    """Serve the real REST app on a loopback port with the given HTTP parser.

    The listening socket is bound and listening before the server thread
    starts, so a client can connect at once: the kernel queues the connection
    until uvicorn accepts it, and no wait for start-up is needed. Logging is
    left unconfigured (`log_config=None`, `log_level=None`), as the service
    leaves it, so the server does not reconfigure the test process's loggers.
    """
    listener = socket.create_server((LOOPBACK, 0))
    config = uvicorn.Config(
        app=rest_server,
        http=request.param,
        loop="asyncio",
        lifespan="off",
        log_config=None,
        log_level=None,
    )
    server = uvicorn.Server(config)

    def serve() -> None:
        asyncio.run(server.serve(sockets=[listener]))

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield listener.getsockname()[1]
    server.should_exit = True
    thread.join(timeout=SERVER_STOP_SECONDS)
    listener.close()
    assert not thread.is_alive(), "the uvicorn server did not stop"


def request_bytes(chunked: bool, size: int) -> bytes:
    """Return a whole POST request carrying `size` bytes of body.

    The body is whitespace: it is refused on its size before anything parses
    it. A chunked body is framed in `CHUNK_BYTES` chunks, like a streaming
    client's.
    """
    head = f"POST {REQUEST_PATH} HTTP/1.1\r\nHost: {LOOPBACK}\r\n"
    head += "Content-Type: application/json\r\n"
    if not chunked:
        head += f"Content-Length: {size}\r\n\r\n"
        return head.encode() + b" " * size
    head += "Transfer-Encoding: chunked\r\n\r\n"
    chunks = []
    for start in range(0, size, CHUNK_BYTES):
        length = min(CHUNK_BYTES, size - start)
        chunks.append(b"%x\r\n" % length + b" " * length + b"\r\n")
    return head.encode() + b"".join(chunks) + b"0\r\n\r\n"


def exchange(port: int, request: bytes) -> Response:
    """Send the whole request, then read until the server closes the connection.

    A reset on the send or the read raises out of here as an OSError, which
    is what fails the test; so does a connection the server never closes,
    through the socket timeout.
    """
    with socket.create_connection(
        (LOOPBACK, port), timeout=SOCKET_TIMEOUT_SECONDS
    ) as client:
        client.sendall(request)
        received = []
        while chunk := client.recv(RECV_BYTES):
            received.append(chunk)
    head, _, body = b"".join(received).partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    return Response(status, json.loads(body))


class TestOversizeRefusalOverASocket:
    """A client still sending an oversize body reads the 413, then a clean close.

    Reading the JSON payload whole proves the 413 arrived intact, and getting
    there without an OSError proves the close was a FIN rather than a reset.
    """

    @pytest.mark.parametrize("refusal", REFUSALS, ids=REFUSAL_IDS)
    def test_reads_the_whole_413_then_the_end_of_the_stream(
        self, server_port, max_request_bytes, refusal
    ):
        request = request_bytes(refusal.chunked, refusal.size(max_request_bytes))

        response = exchange(server_port, request)

        assert response == Response(
            413,
            {
                "detail": (
                    f"Request body exceeds the maximum of {max_request_bytes} "
                    "bytes accepted by this service."
                )
            },
        )

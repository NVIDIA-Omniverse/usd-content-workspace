# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pure-ASGI middleware bounding the size of an inbound REST request body."""

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, MutableMapping, NamedTuple

from notification_common.access_log import record_rejection

logger = logging.getLogger(__name__)

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

DISCARD_SECONDS = 2.0
"""
The longest the discard after a 413 may keep reading, in seconds.

Deliberately a constant rather than a setting: together with the byte ceiling
of twice ``max_bytes`` it bounds what a refused request can cost, and the byte
ceiling already scales with the operator's configured limit.
"""


class _StreamedRefusal(NamedTuple):
    """The counting branch's verdict on a body that crossed ``max_bytes``."""

    bytes_read: int
    """The body bytes counted up to and including the crossing message."""

    body_complete: bool
    """Whether the crossing message ended the body."""


class BodySizeLimitMiddleware:
    """
    Refuse a REST request whose body exceeds ``max_bytes`` with a 413.

    Two branches decide every ``http`` request. When ``content-length`` is
    present and parses as a non-negative integer it is authoritative: an
    oversize declaration is refused on the header alone, before a byte of the
    body is read, and an acceptable one passes straight through to the inner
    application untouched.
    When it is absent or unusable (a chunked body, or a malformed value), the
    body is drained here first and the decision is made once the whole of it,
    or ``max_bytes`` of it, has been seen; the buffered messages are then
    replayed to the inner application, which is only ever invoked for a request
    already known to be within the cap.

    After a refusal the rest of the body is discarded, not ignored, so that the
    client reads the 413 rather than a connection reset. The whole 413 is sent
    first, then the body still on the wire is read only to be thrown away: each
    message is counted and dropped, never parsed, never buffered and never
    passed to the inner application. The discard stops when the body ends, the
    client disconnects, the request's body bytes read in total (including those
    the counting branch read before refusing) pass ``2 * max_bytes``, or
    ``discard_seconds`` (``DISCARD_SECONDS`` by default) elapse, whichever comes
    first. So a refused request costs at most ``2 * max_bytes`` of reading, plus
    the one message that crosses that ceiling, and holds its connection for at
    most ``discard_seconds`` after the 413. The discard exists because of how
    uvicorn closes: once a ``connection: close`` response completes it closes
    the socket, and Linux answers a close with unread data in the receive buffer
    with a TCP RST, which can erase a 413 the client has not read yet (RFC 9112
    section 9.6). Past either bound the close can still be a reset; the 413 is
    on the wire first either way.

    Trusting the declaration on the first branch relies on the ASGI server
    enforcing ``Content-Length`` framing. uvicorn does: with the ``standard``
    extra installed it parses with httptools/llhttp (``http="auto"`` resolves
    to ``HttpToolsProtocol``; h11 is only the fallback when httptools is
    absent), and both parsers frame the body strictly by the declared length
    and reject -- with a 400, before this application is invoked -- a
    duplicate ``Content-Length``, a negative or non-numeric one, and
    ``Content-Length`` combined with ``Transfer-Encoding: chunked``. Swapping
    the ASGI server out, or dropping the ``standard`` extra, means
    re-verifying that. The same shape has first-party precedent in
    ``notification_common``'s
    ``auth/auth_tokens/user_info_service_decoder.py`` (``_read_bounded_body``),
    where ``Content-Length`` is likewise a fast-path optimization and the
    streaming cap is the correctness primitive.

    The discard after a refusal relies on three further server behaviours that
    a server swap must also re-verify. Data sent before the final
    ``more_body: False`` message is flushed at once: the ASGI spec requires it,
    and uvicorn writes to the transport inside ``send``, so the 413 is on the
    wire before the first discarding read. ``receive()`` keeps delivering body
    messages while the response is still open; uvicorn answers every
    ``receive()`` with ``http.disconnect`` once the response has completed, and
    drops body data arriving after that. And the transport closes once the
    final body message completes a ``connection: close`` response, which is
    what still ends the connection when the discard stops early.

    Installed outermost of the user middleware (via ``add_middleware``, which
    inserts at index 0 of that list), it runs ahead of CORS, error handling and
    auth. An oversize request is therefore refused before it is authenticated,
    parsed, or published: the cap is a resource bound, not an authorization
    control. It still runs inside the layers notification-common's
    ``build_middleware_stack`` wraps around the whole Starlette stack,
    outermost first: tracing, the access log, and header forwarding (only
    while OMNI_EVENTS_FORWARD_HEADERS lists a forwardable header). So a refused
    request gets a span while tracing is on, a request-duration point while
    metrics are on, and one call-level access record while access records are
    on, whose ``response.detail.message`` is the 413's detail (see
    ``_refuse``).

    Memory promise: the middleware retains at most ``max_bytes`` of a request
    body. One further ASGI message may be transiently examined and discarded
    when it is the one that crosses the cap, and its size is bounded by the
    server's flow control: uvicorn accumulates the body in ``on_body`` and
    pauses reading on the transport once it exceeds its ``HIGH_WATER_LIMIT``
    of 64 KiB (``uvicorn/protocols/http/flow_control.py``), plus whatever the
    transport had already delivered before the pause took effect -- which is
    why ~128 KiB was observed in practice. The counted messages are released
    before the discard after a refusal starts by construction: they live only
    in ``_count_streamed_body``'s frame, which has returned by then. The
    discard holds one message at a time, which the same flow control bounds.
    Swapping the ASGI server out means re-verifying that bound against the
    replacement's flow-control constant. The promise covers this middleware's
    own buffers. While access records are on, notification-common's access-log
    layer, outside this one, copies the body this middleware reads for an
    operation with a params extractor (both publish routes have one), so the
    bound also needs that layer to release a refused request's copy.
    """

    def __init__(
        self,
        app: ASGIApp,
        max_bytes: int,
        *,
        discard_seconds: float = DISCARD_SECONDS,
    ) -> None:
        """
        :param app: The inner ASGI application.
        :param max_bytes: The largest request body accepted, in bytes. Twice
            this is also the byte ceiling of the discard after a refusal.
        :param discard_seconds: The deadline of the discard after a refusal, in
            seconds. It exists for tests; the service uses the default.
        """
        self.app = app
        self.max_bytes = max_bytes
        self.discard_seconds = discard_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Apply the body-size bound to an ``http`` scope."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared_bytes = self._declared_body_bytes(scope)
        if declared_bytes is not None:
            if declared_bytes > self.max_bytes:
                logger.warning(
                    f"Refusing request to {scope.get('path')}: declared body size "
                    f"{declared_bytes} bytes exceeds the configured limit of "
                    f"{self.max_bytes} bytes"
                )
                await self._refuse(
                    scope, receive, send, bytes_read=0, body_complete=False
                )
                return
            await self.app(scope, receive, send)
            return

        outcome = await self._count_streamed_body(scope, receive)
        if isinstance(outcome, _StreamedRefusal):
            await self._refuse(
                scope, receive, send, outcome.bytes_read, outcome.body_complete
            )
            return
        buffered = outcome

        next_index = 0

        async def replay_receive() -> Message:
            """Hand back the drained messages, then defer to the real receive."""
            nonlocal next_index
            if next_index < len(buffered):
                message = buffered[next_index]
                # Drop the reference as it is handed over so the buffer does
                # not pin the whole body for the life of the request.
                buffered[next_index] = None
                next_index += 1
                return message
            return await receive()

        await self.app(scope, replay_receive, send)

    async def _count_streamed_body(
        self, scope: Scope, receive: Receive
    ) -> list[Message | None] | _StreamedRefusal:
        """
        Read a body of undeclared size until it ends or crosses ``max_bytes``.

        The counted messages live only in this frame. On a refusal it returns
        just the verdict, so once it has returned nothing can pin them while
        the caller's discard runs for up to ``discard_seconds``.

        :param scope: The ASGI connection scope.
        :param receive: The ASGI receive callable.
        :return: The messages read, in order, for replay to the inner
            application when the body is within the cap -- ending with the
            last body message or an ``http.disconnect`` -- or a
            ``_StreamedRefusal`` when it crossed the cap.
        """
        buffered: list[Message | None] = []
        observed_bytes = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                # An ``http.disconnect`` ends the body; hand it on so the inner
                # application sees the peer going away.
                buffered.append(message)
                return buffered
            observed_bytes += len(message.get("body", b""))
            if observed_bytes > self.max_bytes:
                logger.warning(
                    f"Refusing request to {scope.get('path')}: streamed body reached "
                    f"{observed_bytes} bytes, exceeding the configured limit of "
                    f"{self.max_bytes} bytes"
                )
                body_complete = not message.get("more_body", False)
                return _StreamedRefusal(observed_bytes, body_complete)
            buffered.append(message)
            if not message.get("more_body", False):
                return buffered

    def _declared_body_bytes(self, scope: Scope) -> int | None:
        """
        Read the declared body size from the ``content-length`` header.

        :param scope: The ASGI connection scope.
        :return: The declared size in bytes, or None when the header is absent,
            duplicated, unparsable, or negative. None routes the request to the
            draining branch, which counts the body as it arrives.
        """
        declared: int | None = None
        for name, value in scope.get("headers", []):
            if name.lower() != b"content-length":
                continue
            if declared is not None:
                # Conflicting declarations are the classic smuggling
                # shape. Fall through to the counting branch rather
                # than trust either one.
                return None
            try:
                declared = int(value)
            except ValueError:
                return None
            if declared < 0:
                return None
        return declared

    async def _refuse(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        bytes_read: int,
        body_complete: bool,
    ) -> None:
        """
        Send a 413 with the standard ``{"detail": ...}`` JSON error body.

        The whole 413 is sent with ``more_body: True``, which leaves the
        response open; the rest of the body is then discarded, and an empty
        final body message completes the response, at which point uvicorn
        closes the connection. Completing the response before the discard would
        close it at once with the body still unread, which Linux turns into a
        TCP RST; it would also end the discard, because uvicorn answers every
        ``receive()`` with ``http.disconnect`` once the response has completed.

        The response closes the connection. The discard may stop before the
        body ends, at its byte ceiling or its deadline, so the server would
        otherwise sink the remainder off the wire, with no bound of its own,
        and let the client pipeline further requests on the same connection.
        RFC 9110 section 15.5.14 contemplates closing on a 413 for exactly that
        reason. Every 413 closes, even when the discard read the body to its
        end, because the client cannot tell whether it did. uvicorn honours the
        header: ``connection: close`` on a response start clears ``keep_alive``
        and the transport is closed once the final body message is written
        (``uvicorn/protocols/http/httptools_impl.py``, the response-start
        header loop and the response-completion branch). uvicorn's own 500 path
        emits the same header.

        The refusal is first reported to notification-common's access log, so
        the request's one call-level record carries the 413's detail as its
        ``response.detail.message``. That does nothing while access records
        are off.

        :param scope: The ASGI connection scope of the refused request.
        :param receive: The ASGI receive callable, read only to discard.
        :param send: The ASGI send callable.
        :param bytes_read: The body bytes already read before the refusal: 0
            for a declared size, the counted bytes for a streamed body.
        :param body_complete: Whether the body has already ended, in which case
            there is nothing to discard and ``receive`` is not called again.
        """
        detail = (
            f"Request body exceeds the maximum of {self.max_bytes} "
            f"bytes accepted by this service."
        )
        # Before the response starts, so the access-log layer outside this one
        # records this request as refused here, with the same detail the
        # client reads, rather than as a bare 413.
        record_rejection(scope, 413, message=detail)
        body = json.dumps({"detail": detail}).encode()

        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": True})
        if not body_complete:
            disconnected = await self._discard_body(receive, bytes_read)
            if disconnected:
                # The peer is gone and uvicorn treats a disconnected cycle as
                # finished; an ASGI server may raise on a send to it.
                return
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _discard_body(self, receive: Receive, bytes_read: int) -> bool:
        """
        Read and throw away the rest of a refused body, within bounds.

        Each message is counted and dropped before the next read, so at most
        one is held at a time; none is parsed, buffered, or passed to the inner
        application. The discard stops at the first of: a message with
        ``more_body`` false, ``http.disconnect``, a total of more than
        ``2 * max_bytes`` read for the request, or ``discard_seconds``. The byte
        ceiling is inclusive, so a body of exactly twice the limit is read to
        its end and closes cleanly. ``receive`` is never called after the body
        has ended: uvicorn would then block until the deadline.

        :param receive: The ASGI receive callable.
        :param bytes_read: The body bytes the request has already had read.
        :return: True when the discard ended on ``http.disconnect``.
        """
        ceiling = 2 * self.max_bytes
        try:
            async with asyncio.timeout(self.discard_seconds):
                while bytes_read <= ceiling:
                    message = await receive()
                    if message["type"] != "http.request":
                        return True
                    bytes_read += len(message.get("body", b""))
                    more_body = message.get("more_body", False)
                    # Drop the message before awaiting the next one, so two
                    # bodies are never held at once.
                    del message
                    if not more_body:
                        break
        except TimeoutError:
            pass
        return False

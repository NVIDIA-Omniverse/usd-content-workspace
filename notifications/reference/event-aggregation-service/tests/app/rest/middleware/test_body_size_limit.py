# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the body-size-limit ASGI middleware.

These drive the middleware directly at the ASGI level -- a scope, a queued
`receive`, a recording `send`, and a recording inner application -- with no
server and no FastAPI stack in between. That is the only layer at which the
properties that matter can be seen: that the inner application is never
invoked for a refused request, that an accepted streamed body reaches it
intact after having been drained and replayed, and the order of reads and
sends around a refusal. The receive and send fakes share one event log, so a
test can see that the whole 413 went out before the rest of the body was read
and that the response was completed only after that discard. The end-to-end
wiring (the middleware installed outermost of the service's middleware on the
real app, the cap read from settings) is pinned by the REST integration tests
instead, and the close a client sees on a real socket by
test_oversize_refusal_close.py there.

The cap here is a small `MAX_BYTES` rather than the 4 MiB production default so
each case is a handful of bytes; nothing in the middleware is sensitive to the
magnitude of the bound.
"""

import asyncio
import contextlib
import gc
import json
import logging
import re
import weakref

import pytest
import pytest_asyncio

from app.rest.middleware import body_size_limit
from app.rest.middleware.body_size_limit import BodySizeLimitMiddleware
from app.rest.rest_server import rest_server
from tests.helm.conftest import CHART_PATH

MAX_BYTES = 10
OVERSIZE = str(MAX_BYTES + 1).encode()
UNDER_CAP_BYTES = MAX_BYTES - 1
UNDER_CAP = str(UNDER_CAP_BYTES).encode()
LOGGER_NAME = "app.rest.middleware.body_size_limit"
REQUEST_PATH = "/api/v1beta/events"

DISCONNECT = {"type": "http.disconnect"}

# The empty body message that completes a refusal once the discard is over.
FINAL_BODY = {"type": "http.response.body", "body": b"", "more_body": False}

# A discard deadline short enough for a test to sit through, and a far longer
# guard so that a discard which ignores its deadline fails the test instead of
# hanging the suite.
TINY_DISCARD_SECONDS = 0.01
HANG_GUARD_SECONDS = 5.0

# A discard deadline that never passes while a test holds the discard blocked.
LONG_DISCARD_SECONDS = 60.0

# The chart template's fixed post-drain teardown term, and where it is defined.
DEPLOYMENT_TEMPLATE = CHART_PATH / "templates" / "deployment.yaml"
TEARDOWN_TAIL_PATTERN = re.compile(r"\$teardownTailSeconds\s*:=\s*([0-9.]+)")

# Content-length declarations the middleware must not trust: a duplicated
# header (the classic request-smuggling shape), a negative value, and a
# non-numeric one. Each declares -- or, duplicated, agrees on -- a size well
# inside the cap, so a middleware that trusted the declaration would wave an
# oversize body straight through to the inner application. The counting branch
# refuses it instead.
UNTRUSTWORTHY_DECLARATIONS = [
    (b"1", b"1"),
    (b"-1",),
    (b"not-a-number",),
]
UNTRUSTWORTHY_IDS = ["duplicated", "negative", "non_numeric"]


class RecordingApp:
    """An inner ASGI app that records how it was invoked.

    On an ``http`` scope it drains the body through the `receive` it was handed,
    takes `trailing_reads` further reads past the end of the body, and answers
    200. On any other scope it records the invocation and returns.
    """

    def __init__(self, trailing_reads: int = 0) -> None:
        self.scopes: list = []
        self.receives: list = []
        self.received: list = []
        self.trailing: list = []
        self._trailing_reads = trailing_reads

    async def __call__(self, scope, receive, send) -> None:
        self.scopes.append(scope)
        self.receives.append(receive)
        if scope["type"] != "http":
            return
        await self._drain(receive)
        for _ in range(self._trailing_reads):
            self.trailing.append(await receive())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"inner"})

    async def _drain(self, receive) -> None:
        while True:
            message = await receive()
            self.received.append(message)
            if message["type"] != "http.request":
                return
            if not message.get("more_body", False):
                return

    @property
    def was_called(self) -> bool:
        return bool(self.scopes)


class QueuedReceive:
    """An ASGI receive handing back queued messages, then a disconnect.

    The disconnect tail stands in for the real server's behavior once a body is
    exhausted, and lets a test see whether the middleware's replay really does
    fall through to the underlying receive. Given an event log, it appends a
    ``("receive", message)`` entry for each message it hands back.
    """

    def __init__(self, *messages, events: list | None = None) -> None:
        self._queue = list(messages)
        self._events = events
        self.call_count = 0

    async def __call__(self):
        self.call_count += 1
        message = self._queue.pop(0) if self._queue else DISCONNECT
        if self._events is not None:
            self._events.append(("receive", message))
        return message


class StalledReceive:
    """An ASGI receive for a client that stops sending.

    It hands back any queued messages, then never returns. `stalled` is set
    once it has stopped, so a test can act while a read is blocked on it.
    """

    def __init__(self, *messages) -> None:
        self._queue = list(messages)
        self.stalled = asyncio.Event()

    async def __call__(self):
        if self._queue:
            return self._queue.pop(0)
        self.stalled.set()
        await asyncio.get_running_loop().create_future()


class WeakReferenceableMessage(dict):
    """An ASGI message a test can hold a weak reference to; a plain dict cannot
    be weakly referenced."""


class RecordingSend:
    """An ASGI send collecting the response messages it is given.

    Given an event log, it also appends a ``("send", message)`` entry for each.
    """

    def __init__(self, events: list | None = None) -> None:
        self.messages: list = []
        self._events = events

    async def __call__(self, message) -> None:
        self.messages.append(message)
        if self._events is not None:
            self._events.append(("send", message))

    @property
    def status(self) -> int:
        return self.messages[0]["status"]

    @property
    def headers(self) -> dict:
        return dict(self.messages[0]["headers"])

    @property
    def body(self) -> bytes:
        return self.messages[1]["body"]


def http_scope(*content_lengths: bytes) -> dict:
    """Return an http scope declaring a content-length header per argument."""
    headers = [(b"content-type", b"application/json")]
    headers.extend((b"content-length", value) for value in content_lengths)
    return {"type": "http", "path": REQUEST_PATH, "headers": headers}


def body_message(size: int, more_body: bool = False) -> dict:
    """Return an http.request message carrying `size` bytes of body."""
    return {"type": "http.request", "body": b"x" * size, "more_body": more_body}


def kinds(events: list) -> list:
    """Return the kind, ``receive`` or ``send``, of each logged event in order."""
    return [kind for kind, _ in events]


def completion_index(events: list) -> int:
    """Return the position of the first send that completes the response.

    That is the first body message without ``more_body``, after which uvicorn
    closes a ``connection: close`` response.
    """
    return next(
        index
        for index, (kind, message) in enumerate(events)
        if kind == "send"
        and message["type"] == "http.response.body"
        and not message.get("more_body", False)
    )


def last_read_index(events: list) -> int:
    """Return the position of the last receive in the event log."""
    return max(index for index, (kind, _) in enumerate(events) if kind == "receive")


@contextlib.asynccontextmanager
async def discard_in_progress(middleware, scope, receive):
    """Run the middleware as a task until its read stalls, and yield the task.

    The task is cancelled on the way out, so a test that fails mid-way leaves
    no task behind.
    """
    task = asyncio.create_task(middleware(scope, receive, RecordingSend()))
    try:
        await asyncio.wait_for(receive.stalled.wait(), timeout=HANG_GUARD_SECONDS)
        yield task
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def refusals(caplog) -> list:
    """Return the warning records the middleware itself logged.

    Setup records are included alongside the call-phase ones because the
    refusal classes below drive the middleware from an autouse fixture, and
    `caplog.records` holds only the current phase's records.
    """
    records = list(caplog.get_records("setup")) + list(caplog.records)
    return [
        record
        for record in records
        if record.name == LOGGER_NAME and record.levelno == logging.WARNING
    ]


@pytest.fixture(autouse=True)
def capture_middleware_logs(caplog):
    """Capture the middleware's own log records at WARNING and above."""
    caplog.set_level(logging.WARNING, logger=LOGGER_NAME)


@pytest.fixture
def inner():
    """Return the recording inner application."""
    return RecordingApp()


@pytest.fixture
def events():
    """Return the event log the receive and send fakes share."""
    return []


@pytest.fixture
def send(events):
    """Return the recording ASGI send, logging to the shared event log."""
    return RecordingSend(events)


@pytest.fixture
def middleware(inner):
    """Return the middleware under test, wrapping the recording inner app."""
    return BodySizeLimitMiddleware(inner, max_bytes=MAX_BYTES)


@pytest.mark.asyncio
class TestCallOnANonHttpScope:
    """A scope the cap does not apply to is handed straight on.

    A websocket or lifespan scope has no request body to bound, and a lifespan
    scope that never reached the application would leave the app unstarted.
    """

    @pytest.fixture
    def lifespan_scope(self):
        return {"type": "lifespan"}

    async def test_invokes_the_inner_app(self, middleware, inner, send, lifespan_scope):
        await middleware(lifespan_scope, QueuedReceive(), send)

        assert inner.scopes == [lifespan_scope]

    async def test_passes_the_original_receive_through(
        self, middleware, inner, send, lifespan_scope
    ):
        receive = QueuedReceive()

        await middleware(lifespan_scope, receive, send)

        assert inner.receives[0] is receive

    async def test_sends_no_response_of_its_own(self, middleware, send, lifespan_scope):
        await middleware(lifespan_scope, QueuedReceive(), send)

        assert send.messages == []


@pytest.mark.asyncio
class TestCallWithAnOversizeContentLength:
    """A declaration above the cap is refused before the body is read.

    The whole 413 goes out first; only then is the body read, to be discarded,
    and only after that is the response completed.
    """

    @pytest.fixture
    def receive(self, events):
        return QueuedReceive(body_message(MAX_BYTES + 1), events=events)

    @pytest_asyncio.fixture(autouse=True)
    async def refused(self, middleware, receive, send):
        await middleware(http_scope(OVERSIZE), receive, send)

    async def test_responds_with_413(self, send):
        assert send.status == 413

    async def test_does_not_invoke_the_inner_app(self, inner):
        assert inner.was_called is False

    async def test_sends_the_whole_413_before_the_first_read(self, events):
        # The response start and the JSON body both precede the first receive.
        # A middleware that read, or waited for, the body before responding
        # would log the receive first.
        assert [(kind, message["type"]) for kind, message in events[:3]] == [
            ("send", "http.response.start"),
            ("send", "http.response.body"),
            ("receive", "http.request"),
        ]

    async def test_completes_the_response_only_after_the_discard(self, events):
        # Completing the response is what makes uvicorn close the socket, so
        # completing it before the discard would close with the body unread,
        # which is the reset this discard exists to avoid.
        assert completion_index(events) > last_read_index(events)

    async def test_completes_the_response_with_an_empty_final_body(self, events):
        assert events[-1] == ("send", FINAL_BODY)

    async def test_body_states_the_cap_in_the_detail_field(self, send):
        assert json.loads(send.body) == {
            "detail": (
                f"Request body exceeds the maximum of {MAX_BYTES} bytes "
                "accepted by this service."
            )
        }

    async def test_declares_a_json_content_type(self, send):
        assert send.headers[b"content-type"] == b"application/json"

    async def test_declares_the_length_of_the_body_it_sent(self, send):
        assert send.headers[b"content-length"] == str(len(send.body)).encode()

    async def test_asks_the_server_to_close_the_connection(self, send):
        # The discard may stop before the declared body ends, at its byte
        # ceiling or its deadline, and the client cannot tell whether it did,
        # so the connection cannot be reused; the header is what makes the
        # server close it rather than let the client pipeline onto a
        # desynchronized connection.
        assert send.headers[b"connection"] == b"close"

    async def test_logs_one_warning(self, caplog):
        assert len(refusals(caplog)) == 1


@pytest.mark.asyncio
class TestCallWithAnAcceptableContentLength:
    """A declaration at or under the cap passes through untouched.

    Nothing is wrapped and nothing is read here: the declaration is
    authoritative (the ASGI server frames the body by it), so the request
    reaches the inner application exactly as it arrived.
    """

    @pytest.fixture
    def receive(self):
        # The queued body is exactly what the UNDER_CAP declaration announces,
        # as the framing the class docstring describes would produce.
        return QueuedReceive(body_message(UNDER_CAP_BYTES))

    async def test_invokes_the_inner_app(self, middleware, inner, receive, send):
        await middleware(http_scope(UNDER_CAP), receive, send)

        assert inner.was_called is True

    async def test_passes_the_original_receive_unwrapped(
        self, middleware, inner, receive, send
    ):
        await middleware(http_scope(UNDER_CAP), receive, send)

        assert inner.receives[0] is receive

    async def test_accepts_a_declaration_of_exactly_the_cap(
        self, middleware, inner, send
    ):
        receive = QueuedReceive(body_message(MAX_BYTES))

        await middleware(http_scope(str(MAX_BYTES).encode()), receive, send)

        assert inner.was_called is True

    async def test_logs_no_warning(self, middleware, receive, send, caplog):
        await middleware(http_scope(UNDER_CAP), receive, send)

        assert refusals(caplog) == []


@pytest.mark.asyncio
class TestCallWithAnOversizeStreamedBody:
    """Without a usable declaration the body is counted as it arrives."""

    @pytest.fixture
    def receive(self, events):
        # Three chunks of 6 bytes against a cap of 10: the second crosses it.
        return QueuedReceive(
            body_message(6, more_body=True),
            body_message(6, more_body=True),
            body_message(6, more_body=False),
            events=events,
        )

    @pytest_asyncio.fixture(autouse=True)
    async def refused(self, middleware, receive, send):
        await middleware(http_scope(), receive, send)

    async def test_responds_with_413(self, send):
        assert send.status == 413

    async def test_does_not_invoke_the_inner_app(self, inner):
        # The inner app never runs, so the third chunk, read by the discard,
        # is never replayed to it either.
        assert inner.was_called is False

    async def test_refuses_at_the_chunk_that_crosses_the_cap(self, events):
        # Two reads, then the 413: the counting stops at the crossing chunk.
        assert kinds(events).index("send") == 2

    async def test_reads_the_rest_of_the_body_only_after_the_413(self, events):
        # The third chunk is read once the response start and the JSON body are
        # out, and the response is completed after that read.
        assert kinds(events)[2:] == ["send", "send", "receive", "send"]

    async def test_completes_the_response_only_after_the_discard(self, events):
        assert completion_index(events) > last_read_index(events)

    async def test_asks_the_server_to_close_the_connection(self, send):
        # The discard after the refusal may stop before the body ends, at its
        # byte ceiling or its deadline, so the connection is just as unusable
        # as on the declared-length path and must be closed.
        assert send.headers[b"connection"] == b"close"

    async def test_logs_one_warning(self, caplog):
        assert len(refusals(caplog)) == 1


@pytest.mark.asyncio
class TestDiscardAfterARefusal:
    """After the 413, the rest of the body is read only to be thrown away.

    The discard stops at the first of: the end of the body, a disconnect, more
    than twice the cap read for the request in all, or its deadline. Reading
    past the end of the body would block on uvicorn until the deadline, and an
    unbounded discard would let a refused request cost unbounded reading.
    Unless a test says otherwise, the refusal here is on the declared length,
    so no body has been read before the discard starts.
    """

    async def test_stops_at_the_end_of_the_body(self, middleware, send):
        receive = QueuedReceive(
            body_message(3, more_body=True),
            body_message(3, more_body=False),
            body_message(3, more_body=False),
        )

        await middleware(http_scope(OVERSIZE), receive, send)

        assert receive.call_count == 2

    async def test_does_not_read_past_a_crossing_chunk_that_ends_the_body(
        self, middleware, send
    ):
        # The counting branch refuses on a chunk that is also the last one, so
        # the body is already over and there is nothing left to discard.
        receive = QueuedReceive(
            body_message(6, more_body=True),
            body_message(6, more_body=False),
            body_message(6, more_body=False),
        )

        await middleware(http_scope(), receive, send)

        assert receive.call_count == 2

    async def test_stops_once_more_than_twice_the_cap_has_been_read(
        self, middleware, send
    ):
        # 7 + 7 + 7 = 21 crosses the ceiling of 20 on the third read.
        receive = QueuedReceive(*[body_message(7, more_body=True)] * 6)

        await middleware(http_scope(OVERSIZE), receive, send)

        assert receive.call_count == 3

    async def test_counts_the_bytes_read_before_a_streamed_refusal(
        self, middleware, send
    ):
        # The counting branch refuses at 6 + 6 = 12; the discard then crosses
        # the ceiling of 20 at 18 + 6 = 24, two reads later. A discard that
        # started its count from zero would read four chunks instead of two.
        receive = QueuedReceive(*[body_message(6, more_body=True)] * 8)

        await middleware(http_scope(), receive, send)

        assert receive.call_count == 4

    async def test_reads_a_body_of_exactly_twice_the_cap_to_its_end(
        self, middleware, send
    ):
        # The ceiling is inclusive: at 20 bytes read the discard still takes
        # the empty final message, which a `>=` bound would leave unread. The
        # message queued after it is past the end of the body.
        receive = QueuedReceive(
            body_message(MAX_BYTES, more_body=True),
            body_message(MAX_BYTES, more_body=True),
            body_message(0, more_body=False),
            body_message(1, more_body=False),
        )

        await middleware(http_scope(OVERSIZE), receive, send)

        assert receive.call_count == 3

    async def test_completes_the_response_after_stopping_at_the_ceiling(
        self, middleware, send
    ):
        receive = QueuedReceive(*[body_message(7, more_body=True)] * 6)

        await middleware(http_scope(OVERSIZE), receive, send)

        assert send.messages[-1] == FINAL_BODY

    class TestWhenTheClientDisconnects:
        """A disconnect ends the discard, and the response is left as it is.

        The peer is gone and an ASGI server may raise on a send to it, so the
        final body message is not sent.
        """

        @pytest.fixture
        def receive(self):
            return QueuedReceive(
                body_message(3, more_body=True),
                DISCONNECT,
                body_message(3, more_body=False),
            )

        @pytest_asyncio.fixture(autouse=True)
        async def refused(self, middleware, receive, send):
            await middleware(http_scope(OVERSIZE), receive, send)

        async def test_stops_reading(self, receive):
            assert receive.call_count == 2

        async def test_sends_nothing_after_the_413(self, send):
            # Only the response start and the JSON body.
            assert len(send.messages) == 2

    # The root conftest's autouse fixtures freeze the clock for every test, and
    # a frozen `time.monotonic` is also the event loop's clock, so no asyncio
    # deadline would ever pass. `real_asyncio` keeps the clock frozen for
    # everything except the event loop.
    @pytest.mark.freeze_time(real_asyncio=True)
    class TestWhenTheBodyStopsArriving:
        """A client that stops sending is not waited on past the deadline."""

        async def test_completes_the_response_at_the_deadline(self, inner, send):
            middleware = BodySizeLimitMiddleware(
                inner, max_bytes=MAX_BYTES, discard_seconds=TINY_DISCARD_SECONDS
            )

            # The guard turns a discard that ignores its deadline into a
            # failure here rather than a hang.
            await asyncio.wait_for(
                middleware(http_scope(OVERSIZE), StalledReceive(), send),
                timeout=HANG_GUARD_SECONDS,
            )

            assert send.messages[-1] == FINAL_BODY

    # The guard on the wait for the stall needs a real loop clock; see
    # TestWhenTheBodyStopsArriving above.
    @pytest.mark.freeze_time(real_asyncio=True)
    class TestWhileTheDiscardIsBlocked:
        """A discard blocked on a stalled client, with its deadline far off.

        A refused request can sit in this state until the deadline, so this is
        where a cancellation has to get through and where whatever the request
        still holds in memory is held longest.
        """

        @pytest.fixture
        def middleware(self, inner):
            return BodySizeLimitMiddleware(
                inner, max_bytes=MAX_BYTES, discard_seconds=LONG_DISCARD_SECONDS
            )

        async def test_propagates_a_cancellation(self, middleware):
            # A cancelled request task -- uvicorn cancels them when a graceful
            # shutdown timeout runs out -- must end. A discard that swallowed
            # the cancellation along with its own deadline's TimeoutError would
            # instead carry on as if the deadline had passed.
            async with discard_in_progress(
                middleware, http_scope(OVERSIZE), StalledReceive()
            ) as task:
                task.cancel()

                with pytest.raises(asyncio.CancelledError):
                    await task

        async def test_holds_no_counted_message(self, middleware):
            # The counting branch refuses at the second chunk, so the first is
            # buffered and the second is the one that crosses the cap. Neither
            # may stay reachable while the discard waits, or a refused request
            # would pin up to the cap of body for the whole deadline.
            counted = WeakReferenceableMessage(body_message(6, more_body=True))
            crossing = WeakReferenceableMessage(body_message(6, more_body=True))
            references = [weakref.ref(counted), weakref.ref(crossing)]
            receive = StalledReceive(counted, crossing)
            del counted, crossing

            async with discard_in_progress(middleware, http_scope(), receive):
                gc.collect()
                alive = [reference() is not None for reference in references]

            assert alive == [False, False]


@pytest.mark.asyncio
class TestDiscardDeadlineAtShutdown:
    """The discard's deadline fits the chart's fixed post-drain teardown term.

    A discard still running when the REST server stops holds its connection
    open, and uvicorn waits for open connections before it runs the lifespan
    shutdown, whose default handler sleeps. Those two in sequence are the REST
    leg of the teardown, which the chart's `$teardownTailSeconds` must cover.
    Each term is read from where it is defined -- the deadline from the
    middleware entry the real app installs, the sleep from the real app's
    lifespan, the term from the chart template -- so a change to any of them
    that breaks the fit fails here.
    """

    @pytest.fixture
    def discard_seconds(self, inner):
        entry = next(
            middleware
            for middleware in rest_server.user_middleware
            if middleware.cls is BodySizeLimitMiddleware
        )
        installed = entry.cls(inner, *entry.args, **entry.kwargs)
        return installed.discard_seconds

    @pytest_asyncio.fixture
    async def lifespan_shutdown_sleep_seconds(self, mocker):
        sleep = mocker.patch.object(asyncio, "sleep", autospec=True)
        async with rest_server.router.lifespan_context(rest_server):
            pass
        mocker.stop(sleep)
        return sum(call.args[0] for call in sleep.await_args_list)

    @pytest.fixture
    def teardown_tail_seconds(self):
        match = TEARDOWN_TAIL_PATTERN.search(DEPLOYMENT_TEMPLATE.read_text())
        assert match, f"no $teardownTailSeconds in {DEPLOYMENT_TEMPLATE}"
        return float(match.group(1))

    async def test_installs_the_module_deadline(self, discard_seconds):
        # The service passes only `max_bytes`, so the constant the docs and the
        # chart prose cite is the deadline that is actually in force.
        assert discard_seconds == body_size_limit.DISCARD_SECONDS

    async def test_fits_with_the_lifespan_sleep_in_the_teardown_tail(
        self, discard_seconds, lifespan_shutdown_sleep_seconds, teardown_tail_seconds
    ):
        assert (
            discard_seconds + lifespan_shutdown_sleep_seconds <= teardown_tail_seconds
        )


@pytest.mark.asyncio
class TestCallWithAnAcceptableStreamedBody:
    """A streamed body within the cap is replayed to the inner application."""

    @pytest.fixture
    def messages(self):
        return [
            body_message(4, more_body=True),
            body_message(4, more_body=False),
        ]

    @pytest.fixture
    def receive(self, messages):
        return QueuedReceive(*messages)

    async def test_invokes_the_inner_app(self, middleware, inner, receive, send):
        await middleware(http_scope(), receive, send)

        assert inner.was_called is True

    async def test_replays_the_drained_messages_in_order(
        self, middleware, inner, receive, send, messages
    ):
        await middleware(http_scope(), receive, send)

        assert inner.received == messages

    async def test_delegates_to_the_real_receive_past_the_replay(self, receive, send):
        inner = RecordingApp(trailing_reads=1)

        await BodySizeLimitMiddleware(inner, max_bytes=MAX_BYTES)(
            http_scope(), receive, send
        )

        assert inner.trailing == [DISCONNECT]

    async def test_accepts_a_body_of_exactly_the_cap(self, middleware, inner, send):
        receive = QueuedReceive(body_message(MAX_BYTES))

        await middleware(http_scope(), receive, send)

        assert inner.was_called is True

    async def test_logs_no_warning(self, middleware, receive, send, caplog):
        await middleware(http_scope(), receive, send)

        assert refusals(caplog) == []


@pytest.mark.asyncio
class TestCallWhenTheClientDisconnectsMidBody:
    """A disconnect ends the drain and is replayed with the body.

    The inner application has to see the peer going away, or it waits on a
    body message that will never come.
    """

    @pytest.fixture
    def messages(self):
        return [body_message(4, more_body=True), DISCONNECT]

    @pytest.fixture
    def receive(self, messages):
        return QueuedReceive(*messages)

    async def test_invokes_the_inner_app(self, middleware, inner, receive, send):
        await middleware(http_scope(), receive, send)

        assert inner.was_called is True

    async def test_replays_the_disconnect_after_the_body(
        self, middleware, inner, receive, send, messages
    ):
        await middleware(http_scope(), receive, send)

        assert inner.received == messages


@pytest.mark.asyncio
class TestCallWithAnUntrustworthyContentLength:
    """A declaration that cannot be trusted routes to the counting branch.

    Each declaration below claims a size inside the cap, so trusting it would
    admit an oversize body; each is nevertheless honoured as no declaration at
    all, which means a body within the cap still gets through.
    """

    @pytest.mark.parametrize(
        "declarations", UNTRUSTWORTHY_DECLARATIONS, ids=UNTRUSTWORTHY_IDS
    )
    async def test_refuses_an_oversize_body(self, middleware, send, declarations):
        receive = QueuedReceive(body_message(MAX_BYTES + 1))

        await middleware(http_scope(*declarations), receive, send)

        assert send.status == 413

    @pytest.mark.parametrize(
        "declarations", UNTRUSTWORTHY_DECLARATIONS, ids=UNTRUSTWORTHY_IDS
    )
    async def test_accepts_a_body_within_the_cap(
        self, middleware, inner, send, declarations
    ):
        receive = QueuedReceive(body_message(MAX_BYTES))

        await middleware(http_scope(*declarations), receive, send)

        assert inner.was_called is True


def queued_body(*sizes: int, events: list | None = None) -> QueuedReceive:
    """Return a receive handing back one body message per size, the last final."""
    last = len(sizes) - 1
    messages = (
        body_message(size, more_body=index < last) for index, size in enumerate(sizes)
    )
    return QueuedReceive(*messages, events=events)


# Requests the middleware refuses, one per refusal branch: the content-length
# declarations of the scope, and the body chunk sizes that follow.
REFUSED_REQUESTS = {
    "declared": ((OVERSIZE,), (MAX_BYTES + 1,)),
    # Three chunks of 6 bytes against a cap of 10: the second crosses it.
    "streamed": ((), (6, 6, 6)),
}

# Requests the middleware passes on, one per branch.
ACCEPTED_REQUESTS = {
    "declared": ((UNDER_CAP,), (UNDER_CAP_BYTES,)),
    "streamed": ((), (UNDER_CAP_BYTES,)),
}


@pytest.mark.asyncio
class TestRefuseReportsTheRejection:
    """Each refusal is reported to notification-common's access log first.

    The report marks the request as answered before its handler, so the one
    call-level access record of the request carries the 413's detail as its
    message. The report does nothing while access records are off, which is
    why the other classes here run with the real function; the record itself
    is pinned by tests/integration_tests/access_records/test_access_records.py.
    """

    @pytest.fixture
    def record_rejection(self, mocker, events):
        """Patch the report, logging it to the shared event log."""

        def _log(scope, status, *, message=None):
            events.append(("record_rejection", status))

        return mocker.patch.object(
            body_size_limit, "record_rejection", autospec=True, side_effect=_log
        )

    @pytest.fixture(params=list(REFUSED_REQUESTS.values()), ids=list(REFUSED_REQUESTS))
    def refused_request(self, request):
        return request.param

    @pytest.fixture
    def scope(self, refused_request):
        declarations, _ = refused_request
        return http_scope(*declarations)

    @pytest.fixture
    def receive(self, refused_request, events):
        _, sizes = refused_request
        return queued_body(*sizes, events=events)

    @pytest_asyncio.fixture(autouse=True)
    async def refused(self, middleware, scope, receive, send, record_rejection):
        await middleware(scope, receive, send)

    async def test_reports_once_with_413_and_the_body_s_detail(
        self, record_rejection, scope, send
    ):
        record_rejection.assert_called_once_with(
            scope, 413, message=json.loads(send.body)["detail"]
        )

    async def test_reports_the_request_s_own_scope(self, record_rejection, scope):
        # The access-log layer keeps the request's state on the scope object
        # itself, so an equal copy would report nothing.
        assert record_rejection.call_args.args[0] is scope

    async def test_reports_before_the_response_starts(self, events):
        assert kinds(events).index("record_rejection") < kinds(events).index("send")


@pytest.mark.asyncio
class TestCallWithAnAcceptedBodyReportsNoRejection:
    """A request the cap lets through is not reported as refused."""

    @pytest.mark.parametrize(
        ("declarations", "sizes"),
        list(ACCEPTED_REQUESTS.values()),
        ids=list(ACCEPTED_REQUESTS),
    )
    async def test_does_not_report(self, mocker, middleware, send, declarations, sizes):
        record_rejection = mocker.patch.object(
            body_size_limit, "record_rejection", autospec=True
        )

        await middleware(http_scope(*declarations), queued_body(*sizes), send)

        record_rejection.assert_not_called()

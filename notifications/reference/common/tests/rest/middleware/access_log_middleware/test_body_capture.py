# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio

import pytest
from fastapi.testclient import TestClient

from notification_common.access_log import AccessLogHooks, record_rejection
from notification_common.rest.middleware import access_log_middleware
from tests.rest.conftest import (
    PAYLOAD_TOO_LARGE,
    RESOURCE_PATH,
)
from tests.rest.middleware.access_log_middleware.conftest import (
    BATCH_CAP,
    BATCH_FEED_PATH,
    BATCH_PATH,
    JSON_HEADERS,
    SLOW_BATCH_PATH,
    TOO_LARGE_MESSAGE,
    _ReceiveProbe,
    _batch_body,
    _rest_record,
)

#: A bearer token that must never reach an access record.
BEARER_TOKEN = "sentinel-bearer-token"

#: The ways ``_RefuseAfterOneChunk`` refuses: by calling ``record_rejection``
#: and then starting its 413, or by only starting its 413.
RECORD_REJECTION = "record-rejection"
RESPONSE_START = "response-start"
#: The ``response`` of the access record of a request that
#: ``_RefuseAfterOneChunk`` refused, per way of refusing.
REFUSED_RESPONSES = {
    RECORD_REJECTION: {
        "status": PAYLOAD_TOO_LARGE,
        "detail": {"message": TOO_LARGE_MESSAGE},
    },
    RESPONSE_START: {"status": PAYLOAD_TOO_LARGE},
}


def _in_three_chunks(body):
    """Split a body of more than 20 bytes into three chunks, as a client may."""
    return [body[:10], body[10:20], body[20:]]


class _RefuseAfterOneChunk:
    """
    A pure-ASGI middleware that refuses a request with a 413 mid-body.

    It reads one body chunk, refuses, reads the next chunk as a layer that
    discards a refused body does, and ends its response; the handler is never
    reached. ``refusal`` is ``RECORD_REJECTION`` (call ``record_rejection``,
    then start the 413) or ``RESPONSE_START`` (only start the 413). After the
    first read, once refused, and after the second read, it appends to
    ``capturing`` whether the access-log layer is still capturing the body. In
    ``RECORD_REJECTION`` mode, "once refused" is before the 413 starts.
    """

    def __init__(self, app, refusal, capturing):
        self.app = app
        self.refusal = refusal
        self.capturing = capturing

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        call = scope[access_log_middleware._STATE_KEY]
        start = {
            "type": "http.response.start",
            "status": PAYLOAD_TOO_LARGE,
            "headers": [],
        }

        await receive()
        self.capturing.append(call.capturing)
        if self.refusal == RECORD_REJECTION:
            record_rejection(scope, PAYLOAD_TOO_LARGE, message=TOO_LARGE_MESSAGE)
            self.capturing.append(call.capturing)
            await send(start)
        else:
            await send(start)
            self.capturing.append(call.capturing)
        await receive()
        self.capturing.append(call.capturing)
        await send({"type": "http.response.body", "body": b""})


@pytest.fixture(params=[RECORD_REJECTION, RESPONSE_START])
def refusal(request):
    """Each way ``_RefuseAfterOneChunk`` refuses a request."""
    return request.param


@pytest.fixture
def capture_snapshots():
    """The capture states that ``refusing_harness``'s refusing layer saw."""
    return []


@pytest.fixture
def refusing_harness(access_app, batch_hooks, make_asgi, refusal, capture_snapshots):
    """
    An ``AsgiHarness`` whose ``batch_hooks`` app has a ``_RefuseAfterOneChunk``.

    The layer is added with ``add_middleware``, so it runs inside the access-log
    layer, refuses as ``refusal`` says, and appends to ``capture_snapshots``.
    The body is a batch in three chunks, of which the layer reads two.
    """
    app = access_app(batch_hooks)
    app.add_middleware(
        _RefuseAfterOneChunk, refusal=refusal, capturing=capture_snapshots
    )
    harness = make_asgi(app)
    harness.body = _in_three_chunks(_batch_body(2))
    return harness


class TestAccessLogMiddleware:
    class TestCall:
        class TestBodyCapture:
            @pytest.mark.asyncio
            async def test_route_without_an_extractor_gets_the_server_receive(
                self, access_app, batch_hooks, make_asgi
            ):
                # Other operations have extractors, so this pins the gate per
                # operation, not per set of hooks.
                seen = []
                app = access_app(batch_hooks)
                app.add_middleware(_ReceiveProbe, seen=seen)
                harness = make_asgi(app)

                await harness.start(RESOURCE_PATH)

                assert (len(seen), seen[0] is harness.server_receive) == (1, True)

            @pytest.mark.asyncio
            async def test_body_read_in_chunks_reaches_the_extractor_joined(
                self, access_app, batch_hooks, batch_extractor, make_asgi
            ):
                body = _batch_body(2)
                harness = make_asgi(access_app(batch_hooks))
                harness.body = _in_three_chunks(body)

                await harness.start(BATCH_PATH, "POST")

                (extractor_call,) = batch_extractor.call_args_list
                assert extractor_call.args[0].body == body

            def test_event_stream_extractor_receives_the_body(
                self, access_app, access_records
            ):
                bodies = []

                def extractor(params_input):
                    bodies.append(params_input.body)
                    return {}

                TestClient(
                    access_app(
                        AccessLogHooks(params_extractors={"batch_feed": extractor})
                    ),
                    headers=JSON_HEADERS,
                ).post(BATCH_FEED_PATH, content=_batch_body(2))

                assert bodies == [_batch_body(2)]

            @pytest.mark.asyncio
            async def test_route_with_an_extractor_gets_a_capturing_receive(
                self, access_app, batch_hooks, make_asgi
            ):
                seen = []
                app = access_app(batch_hooks)
                app.add_middleware(_ReceiveProbe, seen=seen)
                harness = make_asgi(app)
                harness.body = _batch_body(1)

                await harness.start(BATCH_PATH, "POST")

                assert seen[0] is not harness.server_receive

            @pytest.mark.asyncio
            @pytest.mark.parametrize(
                "count, status",
                [(1, 200), (BATCH_CAP + 1, 422)],
                ids=["handled", "refused-before-the-handler"],
            )
            async def test_body_is_released_when_the_request_ends(
                self, access_app, batch_hooks, make_asgi, count, status
            ):
                harness = make_asgi(access_app(batch_hooks))
                harness.body = _batch_body(count)

                await harness.start(BATCH_PATH, "POST")

                (scope,) = harness.scopes
                assert (
                    harness.sent[0]["status"],
                    scope[access_log_middleware._STATE_KEY].capturing,
                ) == (status, False)

            @pytest.mark.asyncio
            async def test_body_is_released_when_the_request_is_cancelled(
                self, access_app, batch_hooks, make_asgi
            ):
                harness = make_asgi(access_app(batch_hooks))
                harness.body = _batch_body(1)
                task = harness.start(SLOW_BATCH_PATH, "POST")
                await harness.app.hanging.entered.wait()

                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

                (scope,) = harness.scopes
                assert scope[access_log_middleware._STATE_KEY].capturing is False

            @pytest.mark.asyncio
            async def test_body_is_released_when_refused_before_the_handler(
                self, refusing_harness, capture_snapshots
            ):
                # Capturing after the first read shows that the copy was live.
                # The second state is taken right after record_rejection, before
                # any response starts, in that mode, and right after the 413
                # starts in the other. The third, after a further read, shows
                # that the chunk read after the refusal was not copied.
                await refusing_harness.start(BATCH_PATH, "POST")

                assert capture_snapshots == [True, False, False]

            @pytest.mark.asyncio
            async def test_body_is_released_before_a_pre_handler_start_is_forwarded(
                self, refusing_harness
            ):
                # The server's send sees the 413 start after every layer has
                # forwarded it. Only the response-start case discriminates:
                # record_rejection has already released the copy in the other.
                await refusing_harness.start(BATCH_PATH, "POST")

                assert refusing_harness.capturing_at_start is False

            @pytest.mark.asyncio
            async def test_refusal_before_the_handler_is_recorded_without_extracting(
                self, refusing_harness, refusal, batch_extractor, access_records
            ):
                await refusing_harness.start(BATCH_PATH, "POST")

                assert (access_records.records(), batch_extractor.called) == (
                    [
                        _rest_record(
                            f"POST {BATCH_PATH}",
                            operation="batch_publish",
                            response=REFUSED_RESPONSES[refusal],
                        )
                    ],
                    False,
                )

        class TestPrivacy:
            def test_record_has_no_trace_ids_principal_or_token(
                self, client, access_records, access_log_headers
            ):
                access_log_headers({"auth": "Authorization", "rid": "x-request-id"})

                client.get(
                    RESOURCE_PATH,
                    headers={
                        "Authorization": f"Bearer {BEARER_TOKEN}",
                        "x-request-id": "r-1",
                    },
                )

                assert (
                    access_records.record(),
                    BEARER_TOKEN in access_records.text(),
                ) == (
                    {
                        "transport": "REST",
                        "rid": "r-1",
                        "operation": "get_resource",
                        "endpoint": f"GET {RESOURCE_PATH}",
                        "request": {"params": {}},
                        "response": {"status": 200},
                    },
                    False,
                )

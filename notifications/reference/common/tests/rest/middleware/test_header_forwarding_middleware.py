# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The REST capture of forwarded headers, as an ASGI layer and end to end.

End to end, a ``create_app`` application authenticates through the user-info
service, against the in-memory ``OmniverseServices``, under the ``telemetry``
fixture's real SDK tracer: the user-info request made by the authentication
middleware and the route's permission check both go out with the captured
headers and the request span's trace context.
"""

import asyncio

import pytest
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from notification_common import header_forwarding
from notification_common.auth.principal_source import PrincipalSource
from notification_common.header_forwarding import snapshot_forwarded_headers
from notification_common.rest.middleware.header_forwarding_middleware import (
    HeaderForwardingMiddleware,
)
from tests.conftest import (
    CALLER_TOKEN,
    FORWARDED_HEADER,
    FORWARDED_VALUE,
    SERVICE_TOKEN,
    check_permission,
    trace_id_sent,
)
from tests.rest.conftest import SSE_MEDIA_TYPE

CHECK_PATH = "/api/v1/check"
CHECK_STREAM_PATH = "/api/v1/check-stream"

#: What the client sends: its token, and the listed header in upper case.
REQUEST_HEADERS = {
    "Authorization": f"Bearer {CALLER_TOKEN}",
    FORWARDED_HEADER.upper(): FORWARDED_VALUE,
}


class _Recorder:
    """An ASGI app that records the forwarded headers current each time it runs."""

    def __init__(self, raises=None):
        self.seen = []
        self._raises = raises

    async def __call__(self, scope, receive, send):
        self.seen.append(dict(snapshot_forwarded_headers()))
        if self._raises is not None:
            raise self._raises


def _http_scope(*headers):
    return {"type": "http", "headers": list(headers)}


async def _receive():
    return {"type": "http.request", "body": b"", "more_body": False}


async def _send(_message):
    return None


#: The raw form of the listed header, as an ASGI scope carries it.
LISTED_HEADER = (FORWARDED_HEADER.encode(), FORWARDED_VALUE.encode())
#: A request carrying the listed header.
FORWARDING_SCOPE = _http_scope(LISTED_HEADER)
#: Scopes that are not ``http`` but carry the listed header all the same.
WEBSOCKET_SCOPE = {"type": "websocket", "headers": [LISTED_HEADER]}
LIFESPAN_SCOPE = {"type": "lifespan", "headers": [LISTED_HEADER]}


class TestInit:
    def test_warns_at_construction_about_a_dropped_name(
        self, forward_headers, logger_warnings
    ):
        forward_headers(f"{FORWARDED_HEADER},set-cookie")

        HeaderForwardingMiddleware(_Recorder())

        assert [
            "set-cookie" in message
            for message in logger_warnings(header_forwarding.__name__)
        ] == [True]


@pytest.fixture
def forwarding_app(forwarded_header_listed, make_rest_app, omniverse_services):
    """
    A ``create_app`` application that authenticates through user-info, with a
    route that checks a permission and a server-sent-event route whose body
    checks one per event.
    """
    app = make_rest_app(PrincipalSource.USER_INFO_SERVICE)

    @app.get(CHECK_PATH)
    async def check():
        await check_permission(SERVICE_TOKEN)
        return {"ok": True}

    @app.get(CHECK_STREAM_PATH)
    async def check_stream():
        async def _events():
            yield b"data: open\n\n"
            await check_permission(SERVICE_TOKEN)
            yield b"data: checked\n\n"

        return StreamingResponse(_events(), media_type=SSE_MEDIA_TYPE)

    return app


class TestCall:
    @pytest.mark.asyncio
    async def test_the_application_sees_the_captured_headers(
        self, forwarded_header_listed
    ):
        inner = _Recorder()

        await HeaderForwardingMiddleware(inner)(FORWARDING_SCOPE, _receive, _send)

        assert inner.seen == [{FORWARDED_HEADER: FORWARDED_VALUE}]

    @pytest.mark.asyncio
    async def test_the_headers_are_gone_after_the_request(
        self, forwarded_header_listed
    ):
        await HeaderForwardingMiddleware(_Recorder())(FORWARDING_SCOPE, _receive, _send)

        assert snapshot_forwarded_headers() == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [RuntimeError("x"), asyncio.CancelledError()],
        ids=["exception", "cancelled"],
    )
    async def test_the_headers_are_gone_after_the_application_raises(
        self, forwarded_header_listed, error
    ):
        middleware = HeaderForwardingMiddleware(_Recorder(raises=error))

        with pytest.raises(type(error)):
            await middleware(FORWARDING_SCOPE, _receive, _send)

        assert snapshot_forwarded_headers() == {}

    @pytest.mark.asyncio
    async def test_a_second_request_in_the_same_task_sees_nothing(
        self, forwarded_header_listed
    ):
        inner = _Recorder()
        middleware = HeaderForwardingMiddleware(inner)

        await middleware(FORWARDING_SCOPE, _receive, _send)
        await middleware(_http_scope(), _receive, _send)

        assert inner.seen[1] == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "scope", [WEBSOCKET_SCOPE, LIFESPAN_SCOPE], ids=["websocket", "lifespan"]
    )
    async def test_passes_any_other_scope_through_untouched(
        self, forwarded_header_listed, mocker, scope
    ):
        inner = mocker.AsyncMock()

        await HeaderForwardingMiddleware(inner)(scope, _receive, _send)

        inner.assert_awaited_once_with(scope, _receive, _send)

    @pytest.mark.asyncio
    async def test_captures_nothing_for_any_other_scope(self, forwarded_header_listed):
        inner = _Recorder()

        await HeaderForwardingMiddleware(inner)(WEBSOCKET_SCOPE, _receive, _send)

        assert inner.seen == [{}]

    class TestEndToEnd:
        def test_the_user_info_request_carries_the_header(
            self, forwarding_app, omniverse_services
        ):
            TestClient(forwarding_app).get(CHECK_PATH, headers=REQUEST_HEADERS)

            (headers,) = omniverse_services.user_info_headers
            assert (headers[FORWARDED_HEADER], headers["Authorization"]) == (
                FORWARDED_VALUE,
                f"Bearer {CALLER_TOKEN}",
            )

        def test_the_routes_permission_check_carries_the_header(
            self, forwarding_app, omniverse_services
        ):
            TestClient(forwarding_app).get(CHECK_PATH, headers=REQUEST_HEADERS)

            (headers,) = omniverse_services.permission_headers
            assert (headers[FORWARDED_HEADER], headers["Authorization"]) == (
                FORWARDED_VALUE,
                f"Bearer {SERVICE_TOKEN}",
            )

        def test_both_calls_carry_the_request_spans_trace_id(
            self, forwarding_app, omniverse_services, telemetry
        ):
            TestClient(forwarding_app).get(CHECK_PATH, headers=REQUEST_HEADERS)

            trace_id = format(telemetry.span().context.trace_id, "032x")
            assert [
                trace_id_sent(headers)
                for headers in (
                    *omniverse_services.user_info_headers,
                    *omniverse_services.permission_headers,
                )
            ] == [trace_id, trace_id]

        def test_with_tracing_off_neither_call_carries_a_traceparent(
            self, telemetry, tracing, forwarding_app, omniverse_services
        ):
            tracing(False)

            TestClient(forwarding_app).get(CHECK_PATH, headers=REQUEST_HEADERS)

            assert [
                "traceparent" in headers
                for headers in (
                    *omniverse_services.user_info_headers,
                    *omniverse_services.permission_headers,
                )
            ] == [False, False]

        def test_a_check_in_an_event_stream_body_carries_the_header(
            self, forwarding_app, omniverse_services
        ):
            TestClient(forwarding_app).get(CHECK_STREAM_PATH, headers=REQUEST_HEADERS)

            (headers,) = omniverse_services.permission_headers
            assert headers[FORWARDED_HEADER] == FORWARDED_VALUE

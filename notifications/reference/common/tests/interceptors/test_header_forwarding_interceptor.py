# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The gRPC capture of forwarded headers, on its own and on a real server.

The real server is built through ``get_interceptors`` with authentication
through the user-info service, so a call makes the user-info request inside
``AuthInterceptor`` and then its handler's permission check, both against the
in-memory ``OmniverseServices``. That checks that the captured headers stay
set from capture, through authentication, to the handler and the tasks it
creates, which is what the interceptor's no-reset design relies on.
"""

import asyncio
from unittest.mock import MagicMock

import grpc
import pytest

from notification_common import header_forwarding
from notification_common.header_forwarding import snapshot_forwarded_headers
from notification_common.interceptors import header_forwarding_interceptor
from notification_common.interceptors.header_forwarding_interceptor import (
    HeaderForwardingInterceptor,
)
from tests.conftest import (
    CALLER_TOKEN,
    FORWARDED_HEADER,
    FORWARDED_VALUE,
    SERVICE_TOKEN,
    check_permission,
    in_fresh_context,
    trace_id_sent,
)

SERVICE = "test.Forwarding"
CHECK = f"/{SERVICE}/Check"
WATCH = f"/{SERVICE}/Watch"
SPAWN = f"/{SERVICE}/Spawn"

#: A value a capture failure's exception quotes, which must never be logged.
SECRET = "secret-header-value"

#: The headers of an outbound call that forwards ``FORWARDED_HEADER``.
USER_INFO_HEADERS = {
    FORWARDED_HEADER: FORWARDED_VALUE,
    "Authorization": f"Bearer {CALLER_TOKEN}",
}
PERMISSION_HEADERS = {
    FORWARDED_HEADER: FORWARDED_VALUE,
    "Authorization": f"Bearer {SERVICE_TOKEN}",
}


async def _handler(request, context):
    return b"ok"


def _call_details(metadata=()):
    """Return the ``HandlerCallDetails`` of a call carrying ``metadata``."""
    details = MagicMock(spec=grpc.HandlerCallDetails)
    details.method = CHECK
    details.invocation_metadata = metadata
    return details


async def _check(request, context):
    await check_permission(SERVICE_TOKEN)
    return b"ok"


async def _watch(request, context):
    yield b"one"
    await check_permission(SERVICE_TOKEN)
    yield b"two"


async def _spawn(request, context):
    await asyncio.create_task(check_permission(SERVICE_TOKEN))
    return b"ok"


#: The test service: each method makes one permission check, from the handler,
#: after a stream's first message, or from a task the handler creates.
GENERIC_HANDLERS = [
    grpc.method_handlers_generic_handler(
        SERVICE,
        {
            "Check": grpc.unary_unary_rpc_method_handler(_check),
            "Watch": grpc.unary_stream_rpc_method_handler(_watch),
            "Spawn": grpc.unary_unary_rpc_method_handler(_spawn),
        },
    )
]


@pytest.fixture
def channel(
    plain_interceptors,
    access_log_enabled,
    access_records,
    omniverse_services,
    grpc_server,
):
    """
    Return an async callable that starts the test service and returns a channel.

    The server is built through ``get_interceptors``, with the access-log pair
    on and authentication through the user-info service, so call it after the
    forwarded-header list is configured.
    """

    async def _start():
        return (await grpc_server(GENERIC_HANDLERS)).channel

    return _start


def _metadata(*extra):
    """The metadata of a caller that sends its token and ``FORWARDED_HEADER``."""
    return (
        ("authorization", f"Bearer {CALLER_TOKEN}"),
        (FORWARDED_HEADER, FORWARDED_VALUE),
        *extra,
    )


@pytest.mark.asyncio
class TestInit:
    async def test_warns_at_construction_about_a_dropped_name(
        self, forward_headers, logger_warnings
    ):
        forward_headers(f"{FORWARDED_HEADER},cookie")

        HeaderForwardingInterceptor()

        assert [
            "cookie" in message
            for message in logger_warnings(header_forwarding.__name__)
        ] == [True]


@pytest.mark.asyncio
class TestInterceptService:
    @pytest.mark.parametrize(
        "handler",
        [
            grpc.unary_unary_rpc_method_handler(_handler),
            grpc.unary_stream_rpc_method_handler(_handler),
            grpc.stream_unary_rpc_method_handler(_handler),
            grpc.stream_stream_rpc_method_handler(_handler),
            None,
        ],
        ids=["unary-unary", "unary-stream", "stream-unary", "stream-stream", "none"],
    )
    async def test_returns_the_identical_handler(
        self, forwarded_header_listed, mocker, handler
    ):
        result = await HeaderForwardingInterceptor().intercept_service(
            mocker.AsyncMock(return_value=handler),
            _call_details([(FORWARDED_HEADER, FORWARDED_VALUE)]),
        )

        assert result is handler

    async def test_sets_the_captured_headers(self, forwarded_header_listed, mocker):
        # intercept_service never resets what it sets, so it runs in a context
        # of its own, which the assertion then reads.
        fresh = await in_fresh_context(
            HeaderForwardingInterceptor().intercept_service(
                mocker.AsyncMock(return_value=None),
                _call_details([(FORWARDED_HEADER, FORWARDED_VALUE)]),
            )
        )

        assert fresh.run(snapshot_forwarded_headers) == {
            FORWARDED_HEADER: FORWARDED_VALUE
        }

    class TestCaptureFailure:
        @pytest.fixture
        def failing_capture(self, forwarded_header_listed, mocker):
            mocker.patch.object(
                header_forwarding_interceptor.header_forwarding,
                "capture_grpc_metadata",
                side_effect=ValueError(SECRET),
            )

        async def test_logs_one_warning_naming_the_exception_class_only(
            self, failing_capture, logger_warnings, mocker
        ):
            await HeaderForwardingInterceptor().intercept_service(
                mocker.AsyncMock(return_value=None), _call_details()
            )

            assert [
                ("ValueError" in message, SECRET in message)
                for message in logger_warnings(header_forwarding_interceptor.__name__)
            ] == [(True, False)]

        async def test_the_call_proceeds(self, failing_capture, mocker):
            handler = grpc.unary_unary_rpc_method_handler(_handler)

            result = await HeaderForwardingInterceptor().intercept_service(
                mocker.AsyncMock(return_value=handler), _call_details()
            )

            assert result is handler

        async def test_nothing_is_captured(self, failing_capture, mocker):
            fresh = await in_fresh_context(
                HeaderForwardingInterceptor().intercept_service(
                    mocker.AsyncMock(return_value=None), _call_details()
                )
            )

            assert fresh.run(snapshot_forwarded_headers) == {}

    class TestOnARealServer:
        async def test_the_user_info_request_carries_the_header(
            self, forwarded_header_listed, channel, omniverse_services
        ):
            client = await channel()

            await client.unary_unary(CHECK)(b"", metadata=_metadata())

            assert omniverse_services.user_info_headers == [USER_INFO_HEADERS]

        async def test_the_handlers_permission_check_carries_the_header(
            self, forwarded_header_listed, channel, omniverse_services
        ):
            client = await channel()

            await client.unary_unary(CHECK)(b"", metadata=_metadata())

            assert omniverse_services.permission_headers == [PERMISSION_HEADERS]

        async def test_a_check_after_a_streams_first_message_carries_the_header(
            self, forwarded_header_listed, channel, omniverse_services
        ):
            client = await channel()

            async for _ in client.unary_stream(WATCH)(b"", metadata=_metadata()):
                pass

            assert omniverse_services.permission_headers == [PERMISSION_HEADERS]

        async def test_a_task_the_handler_creates_carries_the_header(
            self, forwarded_header_listed, channel, omniverse_services
        ):
            client = await channel()

            await client.unary_unary(SPAWN)(b"", metadata=_metadata())

            assert omniverse_services.permission_headers == [PERMISSION_HEADERS]

        async def test_listed_credentials_and_w3c_headers_are_never_forwarded(
            self, forward_headers, channel, omniverse_services
        ):
            forward_headers(f"{FORWARDED_HEADER},authorization,cookie,traceparent")
            client = await channel()

            await client.unary_unary(CHECK)(
                b"",
                metadata=_metadata(
                    ("cookie", "session=1"),
                    (
                        "traceparent",
                        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
                    ),
                ),
            )

            assert (
                omniverse_services.user_info_headers,
                omniverse_services.permission_headers,
            ) == ([USER_INFO_HEADERS], [PERMISSION_HEADERS])

        async def test_nothing_is_forwarded_with_an_empty_list(
            self, channel, omniverse_services
        ):
            client = await channel()

            await client.unary_unary(CHECK)(b"", metadata=_metadata())

            assert omniverse_services.permission_headers == [
                {"Authorization": f"Bearer {SERVICE_TOKEN}"}
            ]

        async def test_a_later_call_never_sees_an_earlier_calls_headers(
            self, forwarded_header_listed, channel, omniverse_services
        ):
            client = await channel()

            await client.unary_unary(CHECK)(b"", metadata=_metadata())
            await client.unary_unary(CHECK)(
                b"", metadata=(("authorization", f"Bearer {CALLER_TOKEN}"),)
            )

            assert omniverse_services.permission_headers[1] == {
                "Authorization": f"Bearer {SERVICE_TOKEN}"
            }

        async def test_both_calls_carry_the_server_spans_trace_id(
            self, forwarded_header_listed, server_spans, channel, omniverse_services
        ):
            client = await channel()

            await client.unary_unary(CHECK)(b"", metadata=_metadata())

            # The server span ends when the handler returns, before the
            # response is sent, so it is exported by the time the call ends.
            (span,) = server_spans.get_finished_spans()
            trace_id = format(span.context.trace_id, "032x")
            assert [
                trace_id_sent(headers)
                for headers in (
                    *omniverse_services.user_info_headers,
                    *omniverse_services.permission_headers,
                )
            ] == [trace_id, trace_id]

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The operation filter on the gRPC adapter: a dropped call writes no record.

Each scenario is run once with its operation dropped, by the exclude list and
by an include list that leaves it out, and once with it kept. A control call to
``INSIDE_UNARY`` (operation ``inside_unary``, which no scenario uses) follows
each dropped call: its record shows that the server was logging.
"""

from collections.abc import Awaitable, Callable
from typing import NamedTuple

import grpc
import pytest

from notification_common.access_log import AccessLogHooks, record_request_message
from notification_common.access_log import handler_api
from notification_common.interceptors import access_log_interceptor
from notification_common.interceptors.access_log_call import _GrpcCall
from notification_common.interceptors.access_log_interceptor import (
    AccessLogInterceptor,
)
from tests.conftest import in_fresh_context
from tests.interceptors.access_log_interceptor.conftest import (
    DECODE_UNARY,
    INSIDE_BIDI,
    INSIDE_UNARY,
    REQUEST_BYTES,
    SERVER_STREAM,
    UNARY,
    UNDECODABLE,
    UNKNOWN,
    _call_details,
    _drain,
    _publish_event,
    _rpc_error,
)

# Tracing and metrics stay out, so only the access log is under test.
pytestmark = pytest.mark.usefixtures("plain_interceptors")

#: The operation of the control call.
CONTROL_OPERATION = "inside_unary"
#: The messages of a bidirectional stream whose handler records messages 1, 2.
BIDI_MESSAGES = [b"m0", b"m1", b"m2"]


class Scenario(NamedTuple):
    """A call of one operation, and the records it writes when kept."""

    operation: str
    endpoint: str
    run: Callable[..., Awaitable]
    kept_records: int
    hooks: AccessLogHooks | None = None
    authenticated: bool = False


async def _record_every_message(harness):
    """A bidirectional stream whose handler records each message it receives."""
    harness.inside.action = lambda request, _context: record_request_message(
        {"message": request.decode()}
    )
    await _drain(harness.stream_stream(INSIDE_BIDI)(iter(BIDI_MESSAGES)))


SCENARIOS = {
    "unary-ok": Scenario(
        "publish_event", UNARY, lambda h: h.unary(UNARY)(REQUEST_BYTES), 1
    ),
    "authentication-refusal": Scenario(
        "publish_event",
        UNARY,
        lambda h: _rpc_error(h.unary(UNARY)(REQUEST_BYTES)),
        1,
        authenticated=True,
    ),
    "undecodable": Scenario(
        "decode_publish",
        DECODE_UNARY,
        lambda h: _rpc_error(h.unary(DECODE_UNARY)(UNDECODABLE)),
        1,
    ),
    "unwound-batch": Scenario(
        "publish_event",
        UNARY,
        lambda h: h.unary(UNARY)(REQUEST_BYTES),
        2,
        hooks=AccessLogHooks(
            params_extractors={"publish_event": lambda _: [{"i": 0}, {"i": 1}]},
            item_limits={"publish_event": 5},
        ),
    ),
    "server-stream": Scenario(
        "watch_events",
        SERVER_STREAM,
        lambda h: _drain(h.unary_stream(SERVER_STREAM)(REQUEST_BYTES)),
        2,
    ),
    # The opening record, one message record per later message, the closing.
    "bidi-with-messages": Scenario(
        "inside_stream", INSIDE_BIDI, _record_every_message, len(BIDI_MESSAGES) + 1
    ),
}

#: The two ways a list can drop a scenario's operation, by the filter lists.
DROPPING_FILTERS = {
    "exclude": lambda operation: {"exclude": [operation]},
    "include": lambda _operation: {"include": [CONTROL_OPERATION]},
}


async def _control(harness):
    """Make the control call, which a refusal (authentication) may fail."""
    try:
        await harness.unary(INSIDE_UNARY)(REQUEST_BYTES)
    except grpc.aio.AioRpcError:
        pass


@pytest.fixture
def scenario_harness(serve, authentication):
    """Return an async callable that serves a scenario's server."""

    async def _serve(scenario):
        authentication(scenario.authenticated)
        return await serve(scenario.hooks)

    return _serve


@pytest.mark.asyncio
class TestAccessLogInterceptor:
    class TestInterceptService:
        class TestOperationFilter:
            @pytest.mark.parametrize(
                "lists", DROPPING_FILTERS.values(), ids=list(DROPPING_FILTERS)
            )
            @pytest.mark.parametrize(
                "scenario", SCENARIOS.values(), ids=list(SCENARIOS)
            )
            async def test_dropped_call_writes_no_record(
                self,
                scenario_harness,
                operation_filter,
                access_records,
                scenario,
                lists,
            ):
                harness = await scenario_harness(scenario)
                operation_filter(**lists(scenario.operation))

                await scenario.run(harness)
                await _control(harness)

                assert [
                    record["endpoint"] for record in await access_records.wait_for(1)
                ] == [INSIDE_UNARY]

            @pytest.mark.parametrize(
                "scenario", SCENARIOS.values(), ids=list(SCENARIOS)
            )
            async def test_kept_call_writes_its_records(
                self, scenario_harness, operation_filter, access_records, scenario
            ):
                harness = await scenario_harness(scenario)
                operation_filter(include=[scenario.operation])

                await scenario.run(harness)

                records = await access_records.wait_for(scenario.kept_records)
                assert [record["endpoint"] for record in records] == [
                    scenario.endpoint
                ] * scenario.kept_records

            @pytest.mark.parametrize(
                "lists",
                [{"exclude": ["no_such_method"]}, {"include": [CONTROL_OPERATION]}],
                ids=["exclude", "include"],
            )
            async def test_unknown_method_is_still_recorded(
                self, harness, operation_filter, access_records, lists
            ):
                # Its derived name is listed (or not included), but an unknown
                # method has no operation, so the filter never drops it.
                operation_filter(**lists)

                await _rpc_error(harness.unary(UNKNOWN)(REQUEST_BYTES))

                assert await access_records.wait_for(1) == [
                    {
                        "transport": "gRPC",
                        "endpoint": UNKNOWN,
                        "response": {"status": 12, "detail": {"code": "UNIMPLEMENTED"}},
                    }
                ]

            async def test_dropped_call_is_answered_by_its_handler(
                self, harness, operation_filter
            ):
                operation_filter(exclude=["publish_event"])

                assert await harness.unary(UNARY)(REQUEST_BYTES) == b"ok"

            async def test_reported_name_is_matched_not_the_default(
                self, serve, operation_filter, access_records
            ):
                harness = await serve(
                    AccessLogHooks(operation_names={"publish_event": "publish"})
                )
                operation_filter(exclude=["publish"])

                await harness.unary(UNARY)(REQUEST_BYTES)
                await _control(harness)

                assert [
                    record["endpoint"] for record in await access_records.wait_for(1)
                ] == [INSIDE_UNARY]

        class TestCurrentCall:
            """What ``handler_api`` sees as the current call inside the handler."""

            @pytest.fixture
            def seen_in_handler(self, harness):
                """Make ``INSIDE_UNARY`` note the current call; return the notes."""
                seen = []
                harness.inside.action = lambda _request, _context: seen.append(
                    handler_api._current_call.get()
                )
                return seen

            async def test_logged_call_is_its_state(self, harness, seen_in_handler):
                await harness.unary(INSIDE_UNARY)(REQUEST_BYTES)

                (call,) = seen_in_handler
                assert (type(call), call.operation) == (_GrpcCall, CONTROL_OPERATION)

            async def test_dropped_call_is_none(
                self, harness, seen_in_handler, operation_filter
            ):
                operation_filter(exclude=[CONTROL_OPERATION])

                await harness.unary(INSIDE_UNARY)(REQUEST_BYTES)

                assert seen_in_handler == [None]

            @pytest.fixture
            def call_after_interception(self, access_log_enabled, mocker):
                """
                Return an async callable that intercepts a call to ``method``.

                The context the call starts in already holds a call, as a stale
                value would; the callable returns the current call that the
                context holds once the interceptor has resolved the handler.
                """

                async def _intercept(method):
                    handler = grpc.unary_unary_rpc_method_handler(_publish_event)
                    continuation = mocker.AsyncMock(return_value=handler)

                    async def _run():
                        handler_api.set_current_call(mocker.sentinel.stale_call)
                        await AccessLogInterceptor().intercept_service(
                            continuation, _call_details(method)
                        )

                    context = await in_fresh_context(_run())
                    return context[handler_api._current_call]

                return _intercept

            @pytest.mark.parametrize(
                "method, lists",
                [
                    ("/grpc.health.v1.Health/Check", {}),
                    (
                        "/nvidia.omniverse.discovery.capabilities.v2beta."
                        "CapabilitiesService/ListServices",
                        {},
                    ),
                    (UNARY, {"exclude": ["publish_event"]}),
                ],
                ids=["excluded", "excluded-by-prefix", "dropped"],
            )
            async def test_unlogged_call_replaces_an_inherited_call_with_none(
                self, call_after_interception, operation_filter, method, lists
            ):
                operation_filter(**lists)

                assert await call_after_interception(method) is None

            async def test_call_setup_failure_replaces_it_with_none(
                self, call_after_interception, mocker
            ):
                mocker.patch.object(
                    access_log_interceptor, "_GrpcCall", side_effect=RuntimeError
                )

                assert await call_after_interception(UNARY) is None

            async def test_logged_call_replaces_it_with_its_state(
                self, call_after_interception
            ):
                assert type(await call_after_interception(UNARY)) is _GrpcCall

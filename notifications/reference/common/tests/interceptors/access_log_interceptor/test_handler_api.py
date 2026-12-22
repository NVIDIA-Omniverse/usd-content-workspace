# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
``set_response_detail`` and ``record_request_message`` from a gRPC handler.

The ``INSIDE_*`` handlers run the harness's ``inside.action`` for each request
message they receive, so each test sets what the handler calls.
"""

import asyncio

import pytest
import pytest_asyncio
from grpc import StatusCode

from notification_common.access_log import (
    AccessLogHooks,
    record_request_message,
    set_response_detail,
)
from notification_common.config.common_settings import common_settings
from tests.conftest import (
    HANDLER_API_SECRET,
    RaisingMapping,
    setting_response_detail,
)
from tests.interceptors.access_log_interceptor.conftest import (
    INSIDE_BIDI,
    INSIDE_CLIENT_STREAM,
    INSIDE_EARLY,
    INSIDE_READ,
    INSIDE_SERVER_STREAM,
    INSIDE_UNARY,
    REQUEST_BYTES,
    _drain,
    _rpc_error,
)

# Tracing and metrics stay out, so only the access log is under test.
pytestmark = pytest.mark.usefixtures("plain_interceptors")

#: The items an unwound ``inside_unary`` call records, by ``_unwinding_hooks``.
ITEMS = ({"item": "a"}, {"item": "b"}, {"item": "c"})
#: The logger of the gRPC call state, which reports a misplaced call.
GRPC_CALL_LOGGER = "notification_common.interceptors.access_log_call"
#: The messages of a stream whose handler may record some of them.
MESSAGES = [b"m0", b"m1", b"m2", b"m3", b"m4"]
#: The metadata that gives a stream's records their ``rid`` header field.
HEADER_METADATA = (("x-request-id", "r-1"),)


def _unwinding_hooks(**kwargs):
    """Hooks that unwind every ``inside_unary`` call into the three ``ITEMS``."""
    return AccessLogHooks(
        params_extractors={"inside_unary": lambda _: list(ITEMS)},
        item_limits={"inside_unary": len(ITEMS)},
        **kwargs,
    )


@pytest.fixture
def unary_detail(serve, access_records):
    """
    Return an async callable: a unary call whose handler runs ``action``.

    It takes the action, as ``hooks`` the server's hooks (``_unwinding_hooks``
    by default), and as ``expect_error`` whether the call fails; it returns the
    records written once the call has ended.
    """

    async def _call(action, hooks=None, expect_error=False):
        harness = await serve(_unwinding_hooks() if hooks is None else hooks)
        harness.inside.action = action
        call = harness.unary(INSIDE_UNARY)(REQUEST_BYTES)
        if expect_error:
            await _rpc_error(call)
        else:
            await call
        return await access_records.wait_for(1)

    return _call


def _details(records):
    """Return each record's ``response.detail``."""
    return [record["response"]["detail"] for record in records]


@pytest.mark.asyncio
class TestSetResponseDetail:
    async def test_item_gets_its_own_detail_after_code(self, unary_detail):
        records = await unary_detail(
            setting_response_detail([{"n": 0}, {"n": 1}, {"n": 2}])
        )

        assert _details(records) == [{"code": "OK", "n": index} for index in range(3)]

    async def test_code_comes_first(self, unary_detail):
        records = await unary_detail(setting_response_detail([{"n": 0, "a": 1}] * 3))

        assert list(records[0]["response"]["detail"]) == ["code", "n", "a"]

    async def test_service_code_is_dropped(self, unary_detail):
        records = await unary_detail(setting_response_detail({"code": "MINE", "x": 1}))

        assert _details(records) == [{"code": "OK", "x": 1}] * 3

    async def test_shorter_sequence_leaves_the_rest_with_code_only(
        self, unary_detail, handler_api_warnings
    ):
        records = await unary_detail(setting_response_detail([{"n": 0}]))

        assert (_details(records), handler_api_warnings(GRPC_CALL_LOGGER)) == (
            [{"code": "OK", "n": 0}, {"code": "OK"}, {"code": "OK"}],
            [],
        )

    async def test_longer_sequence_drops_the_extra_elements(
        self, unary_detail, handler_api_warnings
    ):
        records = await unary_detail(
            setting_response_detail([{"n": n} for n in range(5)])
        )

        assert (_details(records), handler_api_warnings(GRPC_CALL_LOGGER)) == (
            [{"code": "OK", "n": n} for n in range(3)],
            [],
        )

    async def test_mapping_goes_on_every_item(self, unary_detail):
        records = await unary_detail(setting_response_detail({"x": 1}))

        assert _details(records) == [{"code": "OK", "x": 1}] * 3

    async def test_mapping_goes_on_a_single_record(self, unary_detail):
        records = await unary_detail(
            setting_response_detail({"x": 1}), hooks=AccessLogHooks()
        )

        assert _details(records) == [{"code": "OK", "x": 1}]

    async def test_non_empty_sequence_on_a_single_record_is_ignored(self, unary_detail):
        records = await unary_detail(
            setting_response_detail([{"x": HANDLER_API_SECRET}]), hooks=AccessLogHooks()
        )

        assert _details(records) == [{"code": "OK"}]

    async def test_non_empty_sequence_on_a_single_record_warns_without_the_value(
        self, unary_detail, handler_api_warnings
    ):
        await unary_detail(
            setting_response_detail([{"x": HANDLER_API_SECRET}]), hooks=AccessLogHooks()
        )

        assert handler_api_warnings(GRPC_CALL_LOGGER) == [
            "set_response_detail for operation 'inside_unary' got a sequence, but "
            "the call did not unwind into item records; ignoring it"
        ]

    @pytest.mark.parametrize("empty", [[], ()], ids=["list", "tuple"])
    @pytest.mark.parametrize(
        "hooks",
        [
            AccessLogHooks(
                params_extractors={"inside_unary": lambda _: []},
                item_limits={"inside_unary": len(ITEMS)},
            ),
            AccessLogHooks(),
        ],
        ids=["empty-batch", "single-record"],
    )
    async def test_empty_sequence_is_no_detail_and_no_warning(
        self, unary_detail, handler_api_warnings, hooks, empty
    ):
        # An empty batch never unwinds: like a call with no extractor, it
        # writes one record of empty params without an index.
        records = await unary_detail(setting_response_detail(empty), hooks=hooks)

        assert (
            [(record["request"], record["response"]) for record in records],
            handler_api_warnings(GRPC_CALL_LOGGER),
        ) == ([({"params": {}}, {"status": 0, "detail": {"code": "OK"}})], [])

    async def test_failed_call_keeps_the_error_response_only(self, unary_detail):
        async def _fail(_request, context):
            set_response_detail({"x": HANDLER_API_SECRET})
            await context.abort(StatusCode.NOT_FOUND, "missing")

        records = await unary_detail(_fail, expect_error=True)

        assert _details(records) == [{"code": "NOT_FOUND", "message": "missing"}] * 3

    async def test_sequence_on_a_failed_single_record_call_warns_nothing(
        self, unary_detail, handler_api_warnings
    ):
        # On a failed call the detail is never considered, so a non-empty
        # sequence on a call that did not unwind is not reported either; on
        # success it is
        # (test_non_empty_sequence_on_a_single_record_warns_without_the_value).
        async def _fail(_request, context):
            set_response_detail([{"x": HANDLER_API_SECRET}])
            await context.abort(StatusCode.NOT_FOUND, "missing")

        records = await unary_detail(_fail, hooks=AccessLogHooks(), expect_error=True)

        assert (_details(records), handler_api_warnings(GRPC_CALL_LOGGER)) == (
            [{"code": "NOT_FOUND", "message": "missing"}],
            [],
        )

    async def test_last_call_wins(self, unary_detail):
        def _twice(_request, _context):
            set_response_detail({"x": 1})
            set_response_detail({"y": 2})

        records = await unary_detail(_twice, hooks=AccessLogHooks())

        assert _details(records) == [{"code": "OK", "y": 2}]

    async def test_later_mutation_has_no_effect(self, unary_detail):
        detail = {"x": 1}
        items = [detail]

        def _set_then_mutate(_request, _context):
            set_response_detail(items)
            detail["x"] = 2
            items.append({"x": 3})

        records = await unary_detail(_set_then_mutate)

        assert _details(records) == [
            {"code": "OK", "x": 1},
            {"code": "OK"},
            {"code": "OK"},
        ]

    @pytest.mark.parametrize(
        "detail, refused",
        [
            ({1: HANDLER_API_SECRET}, "a mapping with a int key, not str"),
            ([{"x": 1}, {2: HANDLER_API_SECRET}], "a mapping with a int key, not str"),
            (HANDLER_API_SECRET, "str, not a mapping or a sequence of mappings"),
            (42, "int, not a mapping or a sequence of mappings"),
            (
                [{"x": 1}, HANDLER_API_SECRET],
                "a sequence holding str, not only mappings",
            ),
        ],
        ids=["non-str-key", "item-non-str-key", "str", "int", "non-mapping-item"],
    )
    async def test_invalid_detail_is_refused_with_one_warning(
        self, unary_detail, handler_api_warnings, detail, refused
    ):
        records = await unary_detail(setting_response_detail(detail))

        (warning,) = handler_api_warnings(GRPC_CALL_LOGGER)
        assert (
            _details(records),
            f"for operation 'inside_unary' got {refused}" in warning,
            HANDLER_API_SECRET in warning,
        ) == ([{"code": "OK"}] * 3, True, False)

    async def test_refused_detail_keeps_an_earlier_one(self, unary_detail):
        def _valid_then_invalid(_request, _context):
            set_response_detail({"x": 1})
            set_response_detail({1: HANDLER_API_SECRET})

        records = await unary_detail(_valid_then_invalid, hooks=AccessLogHooks())

        assert _details(records) == [{"code": "OK", "x": 1}]

    async def test_failure_is_logged_by_class_not_raised(
        self, unary_detail, handler_api_warnings
    ):
        records = await unary_detail(
            setting_response_detail(RaisingMapping(HANDLER_API_SECRET))
        )

        assert (_details(records), handler_api_warnings(GRPC_CALL_LOGGER)) == (
            [{"code": "OK"}] * 3,
            ["Could not set the access-log response detail: RuntimeError"],
        )

    async def test_outside_a_call_does_nothing(
        self, access_records, handler_api_warnings
    ):
        set_response_detail({1: HANDLER_API_SECRET})

        assert (access_records.lines(), handler_api_warnings(GRPC_CALL_LOGGER)) == (
            [],
            [],
        )

    async def test_server_stream_ignores_it_silently(
        self, harness, access_records, handler_api_warnings
    ):
        harness.inside.action = setting_response_detail({1: HANDLER_API_SECRET})

        await _drain(harness.unary_stream(INSIDE_SERVER_STREAM)(REQUEST_BYTES))

        _, closing = await access_records.wait_for(2)
        assert (
            closing["response"]["detail"],
            handler_api_warnings(GRPC_CALL_LOGGER),
        ) == ({"code": "OK"}, [])

    async def test_bidi_stream_ignores_it_silently(
        self, harness, access_records, handler_api_warnings
    ):
        # Even an invalid argument: a stream is known before it is validated.
        harness.inside.action = setting_response_detail({1: HANDLER_API_SECRET})

        await _drain(harness.stream_stream(INSIDE_BIDI)(iter([REQUEST_BYTES])))

        _, closing = await access_records.wait_for(2)
        assert (
            closing["response"]["detail"],
            handler_api_warnings(GRPC_CALL_LOGGER),
        ) == ({"code": "OK"}, [])

    async def test_dropped_call_ignores_it_silently(
        self, harness, operation_filter, access_records, handler_api_warnings
    ):
        operation_filter(exclude=["inside_unary"])
        harness.inside.action = setting_response_detail({1: HANDLER_API_SECRET})

        await harness.unary(INSIDE_UNARY)(REQUEST_BYTES)

        assert (access_records.lines(), handler_api_warnings(GRPC_CALL_LOGGER)) == (
            [],
            [],
        )

    async def test_access_logs_off_ignore_it_silently(
        self, serve, access_records, handler_api_warnings, mocker
    ):
        mocker.patch.object(common_settings, "access_log_enabled", False)
        harness = await serve()
        harness.inside.action = setting_response_detail({1: HANDLER_API_SECRET})

        await harness.unary(INSIDE_UNARY)(REQUEST_BYTES)

        assert (access_records.lines(), handler_api_warnings(GRPC_CALL_LOGGER)) == (
            [],
            [],
        )

    async def test_after_the_records_are_written_is_ignored_silently(
        self, unary_detail, access_records, handler_api_warnings
    ):
        late = asyncio.Event()
        tasks = []

        async def _set_late():
            await late.wait()
            set_response_detail({1: HANDLER_API_SECRET})

        records = await unary_detail(
            lambda _request, _context: tasks.append(asyncio.ensure_future(_set_late())),
            hooks=AccessLogHooks(),
        )
        late.set()
        await tasks[0]

        assert (
            _details(records),
            len(access_records.lines()),
            handler_api_warnings(GRPC_CALL_LOGGER),
        ) == ([{"code": "OK"}], 1, [])

    async def test_from_a_task_the_handler_created(self, unary_detail):
        async def _from_task(_request, _context):
            await asyncio.ensure_future(_set_async({"x": 1}))

        records = await unary_detail(_from_task, hooks=AccessLogHooks())

        assert _details(records) == [{"code": "OK", "x": 1}]


async def _set_async(detail):
    set_response_detail(detail)


def _recording(indexes, params=None):
    """An action recording each message whose position is in ``indexes``."""

    def _action(request, _context):
        if MESSAGES.index(request) in indexes:
            record_request_message(
                {"value": request.decode(), "token": HANDLER_API_SECRET}
                if params is None
                else params
            )

    return _action


@pytest_asyncio.fixture
async def stream_harness(serve, access_log_headers):
    """A server whose hooks redact ``token``, with a ``rid`` header field."""
    access_log_headers({"rid": "x-request-id"})
    return await serve(AccessLogHooks(redacted_params={"token"}))


#: Each request-streaming kind: its endpoint and how to call it with messages.
REQUEST_STREAMS = {
    "bidi": (
        INSIDE_BIDI,
        lambda harness, messages: _drain(
            harness.stream_stream(INSIDE_BIDI)(iter(messages), metadata=HEADER_METADATA)
        ),
    ),
    "client-stream": (
        INSIDE_CLIENT_STREAM,
        lambda harness, messages: harness.stream_unary(INSIDE_CLIENT_STREAM)(
            iter(messages), metadata=HEADER_METADATA
        ),
    ),
}


def _message_record(endpoint, operation, index, value):
    """Return the expected request-message record of message ``index``."""
    return {
        "transport": "gRPC",
        "rid": "r-1",
        "operation": operation,
        "endpoint": endpoint,
        "request": {"index": index, "params": {"value": value}},
    }


@pytest.mark.asyncio
class TestRecordRequestMessage:
    @pytest.mark.parametrize(
        "endpoint, call", REQUEST_STREAMS.values(), ids=list(REQUEST_STREAMS)
    )
    async def test_records_the_messages_it_is_called_for_in_order(
        self, stream_harness, access_records, endpoint, call
    ):
        stream_harness.inside.action = _recording({2, 4})
        operation = "inside_stream" if endpoint == INSIDE_BIDI else "inside_batch"

        await call(stream_harness, MESSAGES)

        opening, *messages, closing = await access_records.wait_for(4)
        assert (
            opening["request"]["index"],
            messages,
            "final" in closing["response"],
        ) == (
            0,
            [
                _message_record(endpoint, operation, 2, "m2"),
                _message_record(endpoint, operation, 4, "m4"),
            ],
            True,
        )

    async def test_message_zero_writes_nothing(self, harness, access_records):
        harness.inside.action = _recording({0})

        await _drain(harness.stream_stream(INSIDE_BIDI)(iter(MESSAGES)))

        assert [
            record["request"]["index"] if "request" in record else "closing"
            for record in await access_records.wait_for(2)
        ] == [0, "closing"]

    async def test_before_any_message_writes_nothing(
        self, harness, access_records, handler_api_warnings
    ):
        harness.inside.action = lambda _request, _context: record_request_message(
            {"value": HANDLER_API_SECRET}
        )

        await _drain(harness.stream_stream(INSIDE_EARLY)(iter(MESSAGES[:2])))

        assert (
            [
                record["request"]["index"] if "request" in record else "closing"
                for record in await access_records.wait_for(2)
            ],
            handler_api_warnings(GRPC_CALL_LOGGER),
        ) == ([0, "closing"], [])

    async def test_second_call_for_a_message_writes_one_record(
        self, harness, access_records, handler_api_warnings
    ):
        def _twice(request, _context):
            if request == b"m1":
                record_request_message({"first": True})
                record_request_message({"second": True})

        harness.inside.action = _twice

        await _drain(harness.stream_stream(INSIDE_BIDI)(iter(MESSAGES[:3])))

        _, message, _ = await access_records.wait_for(3)
        assert (message["request"], handler_api_warnings(GRPC_CALL_LOGGER)) == (
            {"index": 1, "params": {"first": True}},
            [
                "record_request_message for operation 'inside_stream' was called "
                "again for request message 1; writing no further record"
            ],
        )

    @pytest.mark.parametrize(
        "operation, call",
        [
            ("inside_unary", lambda h: h.unary(INSIDE_UNARY)(MESSAGES[1])),
            (
                "inside_watch",
                lambda h: _drain(h.unary_stream(INSIDE_SERVER_STREAM)(MESSAGES[1])),
            ),
        ],
        ids=["unary", "server-stream"],
    )
    async def test_unary_request_warns(
        self, harness, handler_api_warnings, operation, call
    ):
        harness.inside.action = _recording({1})

        await call(harness)

        assert handler_api_warnings(GRPC_CALL_LOGGER) == [
            f"record_request_message for operation '{operation}' was called in "
            "a call that is not a client- or bidirectional-streaming gRPC "
            "call; writing no record"
        ]

    async def test_unary_request_writes_no_message_record(
        self, harness, access_records
    ):
        harness.inside.action = _recording({1})

        await _drain(harness.unary_stream(INSIDE_SERVER_STREAM)(MESSAGES[1]))

        assert [
            record.get("request") for record in await access_records.wait_for(2)
        ] == [{"index": 0, "params": {}}, None]

    async def test_after_the_closing_record_writes_nothing(
        self, harness, access_records, handler_api_warnings
    ):
        late = asyncio.Event()
        tasks = []

        async def _record_late():
            await late.wait()
            record_request_message({"late": True})

        def _spawn(request, _context):
            if request == b"m1":
                tasks.append(asyncio.ensure_future(_record_late()))

        harness.inside.action = _spawn
        await _drain(harness.stream_stream(INSIDE_BIDI)(iter(MESSAGES[:2])))
        await access_records.wait_for(2)

        late.set()
        await tasks[0]

        assert (
            len(access_records.lines()),
            handler_api_warnings(GRPC_CALL_LOGGER),
        ) == (2, [])

    async def test_from_a_task_the_handler_created(self, harness, access_records):
        async def _record_async(value):
            record_request_message({"value": value})

        def _from_task(request, _context):
            if request == b"m1":
                return asyncio.ensure_future(_record_async("from-task"))

        harness.inside.action = _from_task

        await _drain(harness.stream_stream(INSIDE_BIDI)(iter(MESSAGES[:3])))

        _, message, _ = await access_records.wait_for(3)
        assert message["request"] == {"index": 1, "params": {"value": "from-task"}}

    async def test_context_read_writes_nothing(
        self, harness, access_records, handler_api_warnings
    ):
        harness.inside.action = lambda _request, _context: record_request_message(
            {"value": HANDLER_API_SECRET}
        )

        await _drain(harness.stream_stream(INSIDE_READ)(iter(MESSAGES[:2])))

        (closing,) = await access_records.wait_for(1)
        assert (
            closing["response"]["final"],
            handler_api_warnings(GRPC_CALL_LOGGER),
        ) == (True, [])

    @pytest.mark.parametrize(
        "params, refused",
        [
            (HANDLER_API_SECRET, "got str, not a mapping"),
            ({1: HANDLER_API_SECRET}, "a int key, not str"),
        ],
        ids=["non-mapping", "non-str-key"],
    )
    async def test_invalid_params_warn_and_write_nothing(
        self, harness, access_records, handler_api_warnings, params, refused
    ):
        harness.inside.action = _recording({1}, params=params)

        await _drain(harness.stream_stream(INSIDE_BIDI)(iter(MESSAGES[:2])))

        records = await access_records.wait_for(2)
        (warning,) = handler_api_warnings(GRPC_CALL_LOGGER)
        assert (len(records), refused in warning, HANDLER_API_SECRET in warning) == (
            2,
            True,
            False,
        )

    async def test_failure_is_logged_by_class_not_raised(
        self, harness, access_records, handler_api_warnings
    ):
        harness.inside.action = _recording(
            {1}, params=RaisingMapping(HANDLER_API_SECRET)
        )

        echoed = await _drain(harness.stream_stream(INSIDE_BIDI)(iter(MESSAGES[:2])))

        assert (echoed, handler_api_warnings(GRPC_CALL_LOGGER)) == (
            MESSAGES[:2],
            ["Could not record an access-log request message: RuntimeError"],
        )

    async def test_dropped_call_writes_nothing(
        self, harness, operation_filter, access_records, handler_api_warnings
    ):
        operation_filter(exclude=["inside_stream"])
        harness.inside.action = _recording({1, 2})

        await _drain(harness.stream_stream(INSIDE_BIDI)(iter(MESSAGES[:3])))

        assert (access_records.lines(), handler_api_warnings(GRPC_CALL_LOGGER)) == (
            [],
            [],
        )

    async def test_access_logs_off_write_nothing(
        self, serve, access_records, handler_api_warnings, mocker
    ):
        mocker.patch.object(common_settings, "access_log_enabled", False)
        harness = await serve()
        harness.inside.action = _recording({1, 2})

        await _drain(harness.stream_stream(INSIDE_BIDI)(iter(MESSAGES[:3])))

        assert (access_records.lines(), handler_api_warnings(GRPC_CALL_LOGGER)) == (
            [],
            [],
        )

    async def test_outside_a_call_does_nothing(
        self, access_records, handler_api_warnings
    ):
        record_request_message({"value": HANDLER_API_SECRET})

        assert (access_records.lines(), handler_api_warnings(GRPC_CALL_LOGGER)) == (
            [],
            [],
        )

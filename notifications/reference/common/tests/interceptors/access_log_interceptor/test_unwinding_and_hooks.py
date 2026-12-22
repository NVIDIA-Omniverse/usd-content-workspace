# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import base64
from unittest.mock import MagicMock

import pytest

from notification_common.access_log import AccessLogHooks, ParamsInput
from tests.interceptors.access_log_interceptor.conftest import (
    ABORT_MESSAGE,
    HANGING_UNARY,
    REJECT_BATCH,
    REQUEST_BYTES,
    SERVER_STREAM,
    UNARY,
    _drain,
    _rpc_error,
)

# Tracing and metrics stay out, so only the access log is under test.
pytestmark = pytest.mark.usefixtures("plain_interceptors")
#: A batch request: ``_split_items`` reads one item per comma-separated part.
BATCH_BYTES = b"a,b,c"
#: Every unwinding operation's ``item_limits`` entry.
ITEM_LIMIT = 3
#: The operations that ``_unwinding_hooks`` gives an extractor and a limit.
UNWINDING_OPERATIONS = (
    "publish_event",
    "reject_batch",
    "hanging_publish",
    "watch_events",
)


def _quoting_extractor(params_input):
    """A params extractor that raises with the request in its message."""
    raise ValueError(params_input.message.decode())


def _split_items(params_input):
    """A params extractor that unwinds a request into one item per part."""
    return [{"item": part} for part in params_input.message.decode().split(",") if part]


def _unwinding_hooks(extractor=_split_items):
    """Return hooks that unwind every ``UNWINDING_OPERATIONS`` entry."""
    return AccessLogHooks(
        params_extractors=dict.fromkeys(UNWINDING_OPERATIONS, extractor),
        item_limits=dict.fromkeys(UNWINDING_OPERATIONS, ITEM_LIMIT),
    )


@pytest.mark.asyncio
class TestAccessLogInterceptor:
    class TestInterceptService:
        class TestUnwinding:
            async def test_ok_call_writes_one_identical_record_per_item(
                self, serve, access_records, access_log_headers
            ):
                access_log_headers({"rid": "x-request-id"})
                harness = await serve(_unwinding_hooks())

                await harness.unary(UNARY)(
                    BATCH_BYTES, metadata=(("x-request-id", "r-1"),)
                )

                assert await access_records.wait_for(3) == [
                    {
                        "transport": "gRPC",
                        "rid": "r-1",
                        "operation": "publish_event",
                        "endpoint": UNARY,
                        "request": {"index": index, "params": {"item": item}},
                        "response": {"status": 0, "detail": {"code": "OK"}},
                    }
                    for index, item in enumerate("abc")
                ]

            async def test_abort_is_repeated_on_every_item(self, serve, access_records):
                harness = await serve(_unwinding_hooks())

                await _rpc_error(harness.unary(REJECT_BATCH)(BATCH_BYTES))

                assert [
                    (record["request"]["index"], record["response"])
                    for record in await access_records.wait_for(3)
                ] == [
                    (
                        index,
                        {
                            "status": 3,
                            "detail": {
                                "code": "INVALID_ARGUMENT",
                                "message": ABORT_MESSAGE,
                            },
                        },
                    )
                    for index in range(3)
                ]

            async def test_empty_sequence_is_one_record_without_an_index(
                self, serve, access_records
            ):
                harness = await serve(_unwinding_hooks())

                await harness.unary(UNARY)(b"")

                (record,) = await access_records.wait_for(1)
                assert record["request"] == {"params": {}}

            async def test_items_beyond_the_limit_are_not_recorded(
                self, serve, access_records
            ):
                harness = await serve(_unwinding_hooks())

                await harness.unary(UNARY)(b"a,b,c,d,e")

                assert [
                    record["request"]
                    for record in await access_records.wait_for(ITEM_LIMIT)
                ] == [
                    {"index": index, "params": {"item": item}}
                    for index, item in enumerate("abc")
                ]

            async def test_auth_refusal_is_one_record_without_extracting(
                self, serve, authentication, access_records
            ):
                extractor = MagicMock(side_effect=_split_items)
                authentication(True)
                harness = await serve(_unwinding_hooks(extractor))

                await _rpc_error(harness.unary(UNARY)(BATCH_BYTES))

                records = await access_records.wait_for(1)
                assert (
                    [(set(record), record["response"]["status"]) for record in records],
                    extractor.called,
                ) == ([({"transport", "operation", "endpoint", "response"}, 16)], False)

            async def test_client_cancel_writes_every_item_as_cancelled(
                self, serve, access_records
            ):
                harness = await serve(_unwinding_hooks())
                call = harness.unary(HANGING_UNARY)(BATCH_BYTES)
                await harness.hang.entered.wait()

                call.cancel()

                assert [
                    (record["request"]["index"], record["response"]["status"])
                    for record in await access_records.wait_for(3)
                ] == [(0, 1), (1, 1), (2, 1)]

            async def test_stream_never_unwinds(self, serve, access_records):
                harness = await serve(_unwinding_hooks())

                await _drain(harness.unary_stream(SERVER_STREAM)(REQUEST_BYTES))

                assert [
                    (record.get("request"), record.get("response", {}).get("final"))
                    for record in await access_records.wait_for(2)
                ] == [({"index": 0, "params": {}}, None), (None, True)]

            async def test_stream_sequence_is_refused_with_a_warning(
                self, serve, access_records, extractor_warnings
            ):
                harness = await serve(_unwinding_hooks())

                await _drain(harness.unary_stream(SERVER_STREAM)(REQUEST_BYTES))
                await access_records.wait_for(2)

                assert extractor_warnings() == [
                    "The access-log params extractor for operation 'watch_events' "
                    "returned list, not a mapping; recording empty params"
                ]

        class TestHooks:
            async def test_rename_replaces_the_default_operation(
                self, serve, access_records
            ):
                harness = await serve(
                    AccessLogHooks(operation_names={"publish_event": "publish"})
                )

                await harness.unary(UNARY)(REQUEST_BYTES)

                (record,) = await access_records.wait_for(1)
                assert record["operation"] == "publish"

            async def test_extractor_receives_the_request_message(
                self, serve, access_records
            ):
                received = []

                def extractor(params_input):
                    received.append(params_input)
                    return {"size": len(params_input.message)}

                harness = await serve(
                    AccessLogHooks(
                        operation_names={"publish_event": "publish"},
                        params_extractors={"publish": extractor},
                    )
                )

                await harness.unary(UNARY)(REQUEST_BYTES)

                (record,) = await access_records.wait_for(1)
                assert (received, record["request"]) == (
                    [
                        ParamsInput(
                            transport="gRPC",
                            operation="publish",
                            default_params={},
                            message=REQUEST_BYTES,
                        )
                    ],
                    {"params": {"size": len(REQUEST_BYTES)}},
                )

            async def test_raising_extractor_records_empty_params(
                self, serve, access_records
            ):
                harness = await serve(
                    AccessLogHooks(
                        params_extractors={"publish_event": _quoting_extractor}
                    )
                )

                await harness.unary(UNARY)(REQUEST_BYTES)

                (record,) = await access_records.wait_for(1)
                assert record["request"] == {"params": {}}

            async def test_raising_extractor_warns_without_its_message(
                self, serve, access_records, extractor_warnings
            ):
                harness = await serve(
                    AccessLogHooks(
                        params_extractors={"publish_event": _quoting_extractor}
                    )
                )

                await harness.unary(UNARY)(REQUEST_BYTES)
                await access_records.wait_for(1)

                (message,) = extractor_warnings()
                assert ("ValueError" in message, REQUEST_BYTES.decode() in message) == (
                    True,
                    False,
                )

            async def test_redaction_applies_after_the_extractor(
                self, serve, access_records
            ):
                harness = await serve(
                    AccessLogHooks(
                        params_extractors={
                            "publish_event": lambda _: {"keep": 1, "secret": "s"}
                        },
                        redacted_params={"secret"},
                    )
                )

                await harness.unary(UNARY)(REQUEST_BYTES)

                (record,) = await access_records.wait_for(1)
                assert record["request"] == {"params": {"keep": 1}}

        class TestHeaderMap:
            async def test_over_length_metadata_is_omitted_alone(
                self, serve, access_records, access_log_headers
            ):
                access_log_headers({"big": "x-big", "rid": "x-request-id"})
                harness = await serve()

                await harness.unary(UNARY)(
                    REQUEST_BYTES,
                    metadata=(("x-big", "a" * 1025), ("x-request-id", "r-1")),
                )

                (record,) = await access_records.wait_for(1)
                assert (record.get("big"), record["rid"]) == (None, "r-1")

            async def test_mapped_metadata_is_copied_onto_the_record(
                self, serve, access_records, access_log_headers
            ):
                access_log_headers({"rid": "X-Request-ID", "tb": "trace-bin"})
                harness = await serve()

                await harness.unary(UNARY)(
                    REQUEST_BYTES,
                    metadata=(("x-request-id", "r-1"), ("trace-bin", b"\x00\x01")),
                )

                (record,) = await access_records.wait_for(1)
                assert list(record.items())[:3] == [
                    ("transport", "gRPC"),
                    ("rid", "r-1"),
                    ("tb", base64.b64encode(b"\x00\x01").decode()),
                ]

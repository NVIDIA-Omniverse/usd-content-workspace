# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio

import pytest
from fastapi.testclient import TestClient

from notification_common.access_log import AccessLogHooks
from notification_common.auth.principal_source import PrincipalSource
from tests.rest.conftest import (
    PAYLOAD_TOO_LARGE,
    AnswerPayloadTooLarge,
)
from tests.rest.middleware.access_log_middleware.conftest import (
    BATCH_CAP,
    BATCH_PATH,
    FAILING_BATCH_PATH,
    FEED_PATH,
    JSON_HEADERS,
    KINDS,
    REJECTED_BATCH_PATH,
    SLOW_BATCH_PATH,
    STREAMED_BATCH_PATH,
    UNCAPPED_BATCH_PATH,
    _batch_body,
    _rest_record,
)


@pytest.fixture
def feed_unwinding_hooks():
    """Hooks whose ``get_feed`` (SSE) extractor returns a sequence of mappings."""
    return AccessLogHooks(
        params_extractors={"get_feed": lambda _: [{"topic": "t"}]},
        item_limits={"get_feed": BATCH_CAP},
    )


@pytest.fixture
def batch_client(access_app, batch_hooks):
    """A ``TestClient`` of an ``access_app`` with ``batch_hooks``."""
    return TestClient(
        access_app(batch_hooks), raise_server_exceptions=False, headers=JSON_HEADERS
    )


def _item_records(endpoint, operation, count, response):
    """Return the expected item records of a batch of ``count`` events."""
    return [
        _rest_record(
            endpoint,
            operation=operation,
            request={"index": index, "params": {"kind": KINDS[index]}},
            response=response,
        )
        for index in range(count)
    ]


class TestAccessLogMiddleware:
    class TestCall:
        class TestUnwinding:
            def test_extractor_receives_the_exact_body_sent(
                self, batch_client, batch_extractor
            ):
                batch_client.post(BATCH_PATH, content=_batch_body(2))

                assert [
                    extractor_call.args[0].body
                    for extractor_call in batch_extractor.call_args_list
                ] == [_batch_body(2)]

            def test_ok_call_writes_one_record_per_item(
                self, batch_client, access_records
            ):
                batch_client.post(BATCH_PATH, content=_batch_body(2))

                assert access_records.records() == _item_records(
                    f"POST {BATCH_PATH}", "batch_publish", 2, {"status": 200}
                )

            def test_header_fields_are_repeated_on_every_item(
                self, batch_client, access_records, access_log_headers
            ):
                access_log_headers({"rid": "x-request-id"})

                batch_client.post(
                    BATCH_PATH,
                    content=_batch_body(2),
                    headers={"x-request-id": "r-1"},
                )

                assert [record["rid"] for record in access_records.records()] == [
                    "r-1",
                    "r-1",
                ]

            @pytest.mark.parametrize(
                "path, operation, status, message",
                [
                    (REJECTED_BATCH_PATH, "batch_reject", 400, "bad batch"),
                    (FAILING_BATCH_PATH, "batch_fail", 500, "Internal Server Error"),
                ],
                ids=["bad-request", "server-error"],
            )
            def test_handler_error_is_repeated_on_every_item(
                self, batch_client, access_records, path, operation, status, message
            ):
                batch_client.post(path, content=_batch_body(2))

                assert access_records.records() == _item_records(
                    f"POST {path}",
                    operation,
                    2,
                    {"status": status, "detail": {"message": message}},
                )

            def test_empty_batch_is_one_record_without_an_index(
                self, batch_client, access_records
            ):
                batch_client.post(BATCH_PATH, content=_batch_body(0))

                assert access_records.records() == [
                    _rest_record(
                        f"POST {BATCH_PATH}",
                        operation="batch_publish",
                        request={"params": {}},
                        response={"status": 200},
                    )
                ]

            def test_items_beyond_the_limit_are_not_recorded(
                self, batch_client, access_records
            ):
                batch_client.post(UNCAPPED_BATCH_PATH, content=_batch_body(5))

                assert access_records.records() == _item_records(
                    f"POST {UNCAPPED_BATCH_PATH}",
                    "batch_uncapped",
                    BATCH_CAP,
                    {"status": 200},
                )

            def test_other_streamed_body_writes_item_records(
                self, batch_client, access_records
            ):
                batch_client.post(STREAMED_BATCH_PATH, content=_batch_body(2))

                assert access_records.records() == _item_records(
                    f"POST {STREAMED_BATCH_PATH}", "batch_stream", 2, {"status": 200}
                )

            def test_validation_422_is_one_call_level_record_without_extracting(
                self, batch_client, batch_extractor, access_records
            ):
                batch_client.post(BATCH_PATH, content=_batch_body(BATCH_CAP + 1))

                assert (access_records.records(), batch_extractor.called) == (
                    [
                        _rest_record(
                            f"POST {BATCH_PATH}",
                            operation="batch_publish",
                            response={"status": 422},
                        )
                    ],
                    False,
                )

            def test_auth_401_is_one_call_level_record_without_extracting(
                self, access_app, batch_hooks, batch_extractor, access_records
            ):
                app = access_app(batch_hooks, principal_source=PrincipalSource.JWT)

                TestClient(app, headers=JSON_HEADERS).post(
                    BATCH_PATH, content=_batch_body(2)
                )

                assert (access_records.records(), batch_extractor.called) == (
                    [
                        _rest_record(
                            f"POST {BATCH_PATH}",
                            operation="batch_publish",
                            response={
                                "status": 401,
                                "detail": {"message": "Invalid Authorization header"},
                            },
                        )
                    ],
                    False,
                )

            def test_added_413_layer_is_one_call_level_record_without_extracting(
                self, access_app, batch_hooks, batch_extractor, access_records
            ):
                app = access_app(batch_hooks)
                app.add_middleware(AnswerPayloadTooLarge)

                TestClient(app, headers=JSON_HEADERS).post(
                    BATCH_PATH, content=_batch_body(2)
                )

                assert (access_records.records(), batch_extractor.called) == (
                    [
                        _rest_record(
                            f"POST {BATCH_PATH}",
                            operation="batch_publish",
                            response={"status": PAYLOAD_TOO_LARGE},
                        )
                    ],
                    False,
                )

            @pytest.mark.asyncio
            async def test_cancelled_call_writes_every_item_as_a_499(
                self, access_app, batch_hooks, make_asgi, access_records
            ):
                harness = make_asgi(access_app(batch_hooks))
                harness.body = _batch_body(2)
                task = harness.start(SLOW_BATCH_PATH, "POST")
                await harness.app.hanging.entered.wait()

                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

                assert access_records.records() == _item_records(
                    f"POST {SLOW_BATCH_PATH}", "batch_slow", 2, {"status": 499}
                )

            def test_event_stream_never_unwinds(
                self, access_app, feed_unwinding_hooks, access_records
            ):
                TestClient(access_app(feed_unwinding_hooks)).get(f"{FEED_PATH}?topic=t")

                endpoint = f"GET {FEED_PATH}"
                assert access_records.records() == [
                    _rest_record(
                        endpoint,
                        operation="get_feed",
                        request={"index": 0, "params": {}},
                    ),
                    _rest_record(
                        endpoint,
                        operation="get_feed",
                        response={"final": True, "status": 200},
                    ),
                ]

            def test_event_stream_sequence_is_refused_with_a_warning(
                self, access_app, feed_unwinding_hooks, extractor_warnings
            ):
                TestClient(access_app(feed_unwinding_hooks)).get(f"{FEED_PATH}?topic=t")

                assert extractor_warnings() == [
                    "The access-log params extractor for operation 'get_feed' "
                    "returned list, not a mapping; recording empty params"
                ]

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Each published event's outcome in its access record, and the error message
a failed call's record carries, end to end.

A publish call that succeeded answers OK (gRPC) or 200 (REST) even when an
event in it failed to publish, so each event's record adds the event's outcome
to `response.detail`: `success`, and `failure_reason` for an event that
failed, the API's own field names. `response.status` stays the call's status
on every record. A call that failed as a whole carries no outcome, only its
error. The mapping from a publishing result to an outcome is pinned row by row
by tests/app/lib/observability/test_access_log_outcomes.py.
"""

import pytest

from app.grpc import event_aggregation_servicer
from app.lib.observability import access_log_outcomes
from app.lib.rabbitmq import rabbitmq_connector
from app.rest import routes
from tests.integration_tests.access_records.conftest import (
    BATCH_ENTRY_POINTS,
    ENTRY_POINTS,
    EVENT_TYPE,
    GRPC_BATCH_PUBLISH,
    GRPC_PUBLISH,
    OTHER_EVENT_TYPE,
    REST_BATCH_PATH,
    REST_BATCH_PUBLISH,
    REST_PUBLISH,
    REST_PUBLISH_PATH,
    SINGLE_ENTRY_POINTS,
    THIRD_EVENT_TYPE,
    grpc_batch,
    grpc_error,
)
from tests.integration_tests.conftest import entry_point_params

from nvidia.omniverse.notifications.publisher.v1beta.event_publisher_pb2 import (
    PublishEventRequest,
)

# The reason the `failed_result` fixture gives, and the one notification-common
# gives every event of a batch it cannot start because the service is shutting
# down. The shutdown row gets the latter from the library itself.
TEST_FAILURE_REASON = "Test failure"
SHUTTING_DOWN = "Service is shutting down"

THREE_EVENTS = [EVENT_TYPE, OTHER_EVENT_TYPE, THIRD_EVENT_TYPE]

SUCCEEDED = {"success": True}
FAILED = {"success": False, "failure_reason": TEST_FAILURE_REASON}


def _details(records: list[dict]) -> list:
    """Each record's `response.detail`, None when it has none."""
    return [record["response"].get("detail") for record in records]


@pytest.fixture
def batch_results(broker):
    """Return a setter of the results the next batch publish returns."""

    def _set(results: list) -> None:
        broker.batch_publish.side_effect = None
        broker.batch_publish.return_value = results

    return _set


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", entry_point_params(BATCH_ENTRY_POINTS))
class TestOutcomesOfABatch:
    """Each item record of a batch carries its own event's outcome beside the
    call's status, which is the same on every record."""

    @pytest.fixture(autouse=True)
    def middle_event_fails(self, batch_results, successful_result, failed_result):
        batch_results([successful_result, failed_result, successful_result])

    async def test_every_item_record_carries_the_call_s_status(self, send, entry_point):
        records = await send(entry_point, THREE_EVENTS)

        assert [r["response"]["status"] for r in records] == [entry_point.ok] * 3

    async def test_each_item_record_carries_its_own_event_s_outcome(
        self, send, entry_point
    ):
        # gRPC records keep the call's `code` beside the outcome.
        records = await send(entry_point, THREE_EVENTS)

        assert _details(records) == [
            {**entry_point.ok_detail, **SUCCEEDED},
            {**entry_point.ok_detail, **FAILED},
            {**entry_point.ok_detail, **SUCCEEDED},
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", entry_point_params(BATCH_ENTRY_POINTS))
class TestOutcomesOfABatchWhileShuttingDown:
    """A batch the service cannot start still answers OK, and every event's
    record says it was not published, and why."""

    async def test_every_item_record_carries_the_shutdown_failure(
        self, mocker, send, entry_point, broker
    ):
        # The library's own batch publish, on a connector that is closing,
        # answers for every event; no broker is reached.
        mocker.patch.object(rabbitmq_connector, "closing", True)
        broker.batch_publish.side_effect = rabbitmq_connector.batch_publish
        records = await send(entry_point, THREE_EVENTS)

        assert (
            _details(records)
            == [
                {
                    **entry_point.ok_detail,
                    "success": False,
                    "failure_reason": SHUTTING_DOWN,
                }
            ]
            * 3
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", entry_point_params(SINGLE_ENTRY_POINTS))
class TestOutcomeOfAPublish:
    """A single publish's record carries its event's outcome too, as the call
    answers OK whether or not the event was published."""

    async def test_record_carries_the_success(self, send, entry_point):
        records = await send(entry_point, [EVENT_TYPE])

        assert _details(records) == [{**entry_point.ok_detail, **SUCCEEDED}]

    async def test_record_carries_the_failure(
        self, send, entry_point, broker, failed_result
    ):
        broker.publish.return_value = failed_result
        records = await send(entry_point, [EVENT_TYPE])

        assert _details(records) == [{**entry_point.ok_detail, **FAILED}]

    async def test_record_status_is_still_the_call_s_success(
        self, send, entry_point, broker, failed_result
    ):
        broker.publish.return_value = failed_result
        records = await send(entry_point, [EVENT_TYPE])

        assert [r["response"]["status"] for r in records] == [entry_point.ok]


class TestFailureReasonIsTheClientS:
    """A failed event's recorded reason is the text its client reads."""

    def test_rest_record_quotes_the_response_s_reason(
        self,
        client,
        auth_headers,
        sentinel_rest_event,
        broker,
        failed_result,
        access_records_written,
    ):
        broker.publish.return_value = failed_result
        response = client.post(
            REST_PUBLISH_PATH,
            json={"event": sentinel_rest_event(EVENT_TYPE)},
            headers=auth_headers,
        )
        (record,) = access_records_written()

        assert (
            record["response"]["detail"]["failure_reason"]
            == response.json()["result"]["failure_reason"]
        )

    @pytest.mark.asyncio
    async def test_grpc_record_quotes_the_response_s_reason(
        self, rig, broker, failed_result, access_records_written, calls_finished
    ):
        broker.publish.return_value = failed_result
        response = await rig.stub.PublishEvent(
            PublishEventRequest(event=rig.grpc_event(EVENT_TYPE)), metadata=rig.metadata
        )
        await calls_finished.wait()
        (record,) = access_records_written()

        assert (
            record["response"]["detail"]["failure_reason"]
            == response.result.failure_reason
        )


@pytest.mark.asyncio
class TestNoOutcomeOnAFailedCall:
    """A call that failed as a whole carries only its error, and no event's
    outcome: not when it failed before its handler reported one, as a
    permission refusal and an empty batch do, and not when the handler had
    reported the outcomes and then failed."""

    @pytest.mark.parametrize(
        ("entry_point", "module", "builder"),
        [
            pytest.param(
                REST_PUBLISH, routes, "publishing_result_to_rest", id="rest publish"
            ),
            pytest.param(
                REST_BATCH_PUBLISH,
                routes,
                "publishing_result_to_rest",
                id="rest batch publish",
            ),
            pytest.param(
                GRPC_PUBLISH,
                event_aggregation_servicer,
                "grpc_publishing_result",
                id="grpc PublishEvent",
            ),
            pytest.param(
                GRPC_BATCH_PUBLISH,
                event_aggregation_servicer,
                "grpc_publishing_results",
                id="grpc BatchPublishEvents",
            ),
        ],
    )
    async def test_call_that_fails_after_reporting_carries_no_outcome(
        self, mocker, send, entry_point, module, builder
    ):
        # The events publish, the handler reports their outcomes, and then
        # building the response fails, so the call fails as a whole. The spy
        # shows the report was made, so the row cannot pass on a handler that
        # never reported.
        reported = mocker.spy(access_log_outcomes, "set_response_detail")
        mocker.patch.object(module, builder, side_effect=RuntimeError("boom"))
        records = await send(entry_point, [EVENT_TYPE])

        assert (
            reported.call_count,
            ["success" in (d or {}) for d in _details(records)],
        ) == (1, [False])

    @pytest.mark.parametrize("entry_point", entry_point_params(ENTRY_POINTS))
    async def test_permission_refusal_carries_no_outcome(
        self, send, entry_point, publishing_refused
    ):
        records = await send(entry_point, [EVENT_TYPE])

        assert ["success" in (d or {}) for d in _details(records)] == [False]

    @pytest.mark.parametrize("entry_point", entry_point_params(BATCH_ENTRY_POINTS))
    async def test_empty_batch_carries_no_outcome(self, send, entry_point):
        records = await send(entry_point, [])

        assert ["success" in (d or {}) for d in _details(records)] == [False]


@pytest.mark.asyncio
class TestRestErrorMessages:
    """A REST record of a failed call carries the same message a gRPC record
    of the same failure does."""

    @pytest.fixture
    def refused_messages(self, rig, access_records_written, calls_finished):
        """Return a sender of one refused publish per transport, returning
        each call's recorded messages."""

        async def _send() -> tuple[list, list]:
            rig.client.post(
                REST_PUBLISH_PATH,
                json={"event": rig.rest_event(EVENT_TYPE)},
                headers=rig.headers,
            )
            rest = [d.get("message") for d in _details(access_records_written())]
            await GRPC_PUBLISH.send(rig, [EVENT_TYPE])
            await calls_finished.wait()
            grpc = [d.get("message") for d in _details(access_records_written())]
            return rest, grpc

        return _send

    async def test_rest_permission_refusal_carries_the_grpc_message(
        self, refused_messages, publishing_refused
    ):
        rest, grpc = await refused_messages()

        assert rest == grpc

    async def test_rest_permission_refusal_carries_the_exception_class(
        self, refused_messages, publishing_refused
    ):
        # Keeps the row above from passing on two records with no message.
        rest, _ = await refused_messages()

        assert rest == ["PermissionError"]

    async def test_empty_rest_batch_carries_the_client_s_message(
        self, client, auth_headers, access_records_written
    ):
        response = client.post(
            REST_BATCH_PATH, json={"events": []}, headers=auth_headers
        )

        assert [d["message"] for d in _details(access_records_written())] == [
            response.json()["detail"]
        ]

    async def test_empty_grpc_batch_carries_the_client_s_message(
        self, rig, access_records_written, calls_finished
    ):
        # The REST row above, on gRPC, which carried it before REST did.
        error = await grpc_error(
            rig.stub.BatchPublishEvents(grpc_batch(rig, []), metadata=rig.metadata)
        )
        await calls_finished.wait()

        assert [d["message"] for d in _details(access_records_written())] == [
            error.details()
        ]

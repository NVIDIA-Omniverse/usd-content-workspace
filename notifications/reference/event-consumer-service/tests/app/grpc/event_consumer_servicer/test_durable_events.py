# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The durable RPCs: the ack stream's settling, the event responses and their span
events, and the queue-CRUD handlers' request logging and update arguments in
both modes of the RabbitMQ management API switch.
"""

import copy
import logging

import aio_pika
import grpc
import pytest
from unittest.mock import AsyncMock, MagicMock

from notification_common.errors.error_details import ErrorDetails
from notification_common.errors.errors import UnprocessableError
from notification_common.storage.event_types import STORAGE_CREATED

from app.grpc import servicer_base
from app.grpc import event_consumer_servicer as servicer_module
from app.grpc.event_consumer_servicer import (
    EventConsumerServicer,
)
from app.lib.models.event_message import EventMessage
from app.lib.observability.consumer_metrics import consumer_metrics
from app.lib.rabbitmq import DurableQueueConsumer, capacity_guard
from app.lib.rabbitmq.ack_tracker import AckTracker
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeDurableEventsRequest,
    ConsumeDurableEventsWithAcksRequest,
    CreateDurableQueueRequest,
    FilterGroup as ProtoFilterGroup,
    UpdateDurableQueueRequest,
    UpdateDurableQueueResponse,
)
from tests.app.grpc.event_consumer_servicer.rpcs import (
    FILTER_RESOURCE_ID,
    VALID_QUEUE_ID,
    empty_async_iterator,
    install_create_durable_queue,
    install_update_durable_queue,
    proto_filter_group,
)
from tests.fixtures.span_events import (
    SENTINEL_EVENT,
    SENTINEL_EVENT_TYPE,
    SENTINEL_PRINCIPAL,
    SENTINELS,
    carries_any,
    span_event_values,
    streamed_event_attributes,
)
from tests.fixtures.broker_returns import returns_of

#: A filter group the model refuses: a storage event type needs resource
#: filters.
_MALFORMED_PROTO_GROUP = ProtoFilterGroup(event_type=STORAGE_CREATED)


class TestConsumeDurableEventsWithAcksEmptyStream:

    @pytest.mark.asyncio
    async def test_returns_cleanly_when_client_sends_no_messages(
        self, servicer, mock_context, mocker
    ):
        # ConsumeDurableEventsWithAcks admits on the durable pool
        # (raise_if_at_capacity(durable_pool=True)), which is the same
        # entry point the non-durable path uses with the default
        # argument -- so one patch target covers both. The autouse
        # before_each already neutralizes this method; re-patching here
        # is redundant but kept deliberately, to name the admission call
        # this test has to get past before it can reach the empty-stream
        # behavior it actually asserts. patch.object on the singleton
        # (not the string form) so a rename fails at the patch site.
        mocker.patch.object(capacity_guard, "raise_if_at_capacity")

        responses = [
            r
            async for r in servicer.ConsumeDurableEventsWithAcks(
                empty_async_iterator(), mock_context
            )
        ]

        assert responses == []


def _tracked_message(delivery_tag, settle_log):
    """
    An aio-pika incoming message whose settles are recorded in ``settle_log``.

    The log is shared across every message in a test, so the ORDER of settles
    across different messages is observable -- which is what pins "acks are
    processed before nacks" rather than merely "both happened".
    """
    message = AsyncMock(spec=aio_pika.abc.AbstractIncomingMessage)
    message.delivery_tag = delivery_tag

    async def _record_ack():
        settle_log.append(("ack", delivery_tag))

    async def _record_nack(requeue=True):
        settle_log.append(("nack", delivery_tag, requeue))

    # aio-pika's own default: a reject without requeue=True drops the
    # message (to the dead-letter exchange), so a missing argument shows up.
    async def _record_reject(requeue=False):
        settle_log.append(("reject", delivery_tag, requeue))

    message.ack = AsyncMock(side_effect=_record_ack)
    message.nack = AsyncMock(side_effect=_record_nack)
    message.reject = AsyncMock(side_effect=_record_reject)
    return message


class TestListenForDurableAcks:
    """
    _listen_for_durable_acks settles each requested tag and tolerates
    unknown ones.

    Driven against the REAL ``AckTracker`` rather than a mock: the
    unknown-tag contract these tests turn on is the tracker's own KeyError,
    and a mock tracker would let the listener "pass" against a KeyError the
    production tracker does not actually raise. The observable is the
    aio-pika message's ``ack`` / ``reject`` / ``nack`` spies: a client nack
    goes to the broker as a reject with requeue, which spends the queue's
    delivery limit on every supported RabbitMQ version (a broker-level nack
    does not on 4.3 and later).
    """

    @staticmethod
    async def _request_iter(*requests):
        for request in requests:
            yield request

    @classmethod
    async def _drive(cls, tracker, *requests):
        async for _ in EventConsumerServicer._listen_for_durable_acks(
            cls._request_iter(*requests), tracker
        ):
            pass

    @pytest.mark.asyncio
    async def test_acks_each_requested_tag(self):
        tracker = AckTracker()
        settle_log = []
        tracker.track(_tracked_message(1, settle_log))
        tracker.track(_tracked_message(2, settle_log))

        await self._drive(
            tracker, ConsumeDurableEventsWithAcksRequest(ack_delivery_tags=[1, 2])
        )

        assert settle_log == [("ack", 1), ("ack", 2)]

    @pytest.mark.asyncio
    async def test_logs_warning_on_unknown_tag(self, mocker):
        # An ack for an unknown delivery tag raises KeyError inside the
        # tracker; the listener swallows it and logs a warning so one stale
        # tag does not crash the stream.
        mock_logger = mocker.patch.object(servicer_module, "logger")

        await self._drive(
            AckTracker(), ConsumeDurableEventsWithAcksRequest(ack_delivery_tags=[42])
        )

        mock_logger.warning.assert_called_once_with(
            "Received ack for unknown delivery_tag=%s", 42
        )

    @pytest.mark.asyncio
    async def test_rejects_each_nacked_tag_with_requeue(self):
        # requeue=True is the whole point of the verb: a nacked message goes
        # back on its queue for redelivery. requeue=False would silently drop
        # it, which is what an ack is for.
        tracker = AckTracker()
        settle_log = []
        message_one = _tracked_message(1, settle_log)
        message_two = _tracked_message(2, settle_log)
        tracker.track(message_one)
        tracker.track(message_two)

        await self._drive(
            tracker, ConsumeDurableEventsWithAcksRequest(nack_delivery_tags=[1, 2])
        )

        message_one.reject.assert_awaited_once_with(requeue=True)
        message_two.reject.assert_awaited_once_with(requeue=True)

    @pytest.mark.asyncio
    async def test_a_nacked_tag_is_not_nacked_at_the_broker(self):
        tracker = AckTracker()
        settle_log = []
        message = _tracked_message(1, settle_log)
        tracker.track(message)

        await self._drive(
            tracker, ConsumeDurableEventsWithAcksRequest(nack_delivery_tags=[1])
        )

        message.nack.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_acks_are_settled_before_nacks(self):
        # The documented precedence for a tag in both fields is a consequence
        # of this ordering, so the ordering itself is the contract. The
        # request lists the nack tag first, so an implementation that simply
        # walked the request's fields in declaration order would fail here.
        tracker = AckTracker()
        settle_log = []
        tracker.track(_tracked_message(1, settle_log))
        tracker.track(_tracked_message(2, settle_log))

        await self._drive(
            tracker,
            ConsumeDurableEventsWithAcksRequest(
                nack_delivery_tags=[1], ack_delivery_tags=[2]
            ),
        )

        assert settle_log == [("ack", 2), ("reject", 1, True)]

    @pytest.mark.asyncio
    async def test_tag_in_both_fields_is_acked_not_nacked(self):
        tracker = AckTracker()
        settle_log = []
        message = _tracked_message(1, settle_log)
        tracker.track(message)

        await self._drive(
            tracker,
            ConsumeDurableEventsWithAcksRequest(
                ack_delivery_tags=[1], nack_delivery_tags=[1]
            ),
        )

        message.ack.assert_awaited_once()
        assert returns_of(message) == 0

    @pytest.mark.asyncio
    async def test_tag_in_both_fields_still_attempts_the_nack(self, mocker):
        # The precedence must come from the ack having already removed the
        # tag, not from the listener skipping the nack loop: the nack IS
        # attempted, hits the tracker's unknown-tag KeyError, and is
        # swallowed. Asserting only "the message was not nacked" would pass
        # for an implementation that dropped nack_delivery_tags entirely.
        tracker = AckTracker()
        settle_log = []
        tracker.track(_tracked_message(1, settle_log))
        spy = mocker.patch.object(
            tracker, "requeue_failed", wraps=tracker.requeue_failed
        )

        await self._drive(
            tracker,
            ConsumeDurableEventsWithAcksRequest(
                ack_delivery_tags=[1], nack_delivery_tags=[1]
            ),
        )

        spy.assert_awaited_once_with(1)

    @pytest.mark.asyncio
    async def test_logs_warning_on_unknown_nack_tag(self, mocker):
        mock_logger = mocker.patch.object(servicer_module, "logger")

        await self._drive(
            AckTracker(), ConsumeDurableEventsWithAcksRequest(nack_delivery_tags=[42])
        )

        mock_logger.warning.assert_called_once_with(
            "Received nack for unknown delivery_tag=%s", 42
        )

    @pytest.mark.asyncio
    async def test_unknown_nack_tag_does_not_stop_later_settles(self):
        # One stale tag from a client that is behind must not take the stream
        # down: the tags after it in the same request, and the requests after
        # it in the stream, are still settled.
        tracker = AckTracker()
        settle_log = []
        tracker.track(_tracked_message(1, settle_log))
        tracker.track(_tracked_message(2, settle_log))

        await self._drive(
            tracker,
            ConsumeDurableEventsWithAcksRequest(nack_delivery_tags=[999, 1]),
            ConsumeDurableEventsWithAcksRequest(nack_delivery_tags=[2]),
        )

        assert settle_log == [("reject", 1, True), ("reject", 2, True)]

    @pytest.mark.asyncio
    async def test_records_a_client_nack_metric_per_settled_tag(self, mocker):
        tracker = AckTracker()
        settle_log = []
        tracker.track(_tracked_message(1, settle_log))
        tracker.track(_tracked_message(2, settle_log))
        record = mocker.patch.object(consumer_metrics, "record_client_nack")

        await self._drive(
            tracker, ConsumeDurableEventsWithAcksRequest(nack_delivery_tags=[1, 2])
        )

        assert record.call_count == 2

    @pytest.mark.asyncio
    async def test_does_not_record_a_client_nack_metric_for_unknown_tag(self, mocker):
        # The counter has to mean "a message went back on a queue". Counting
        # the KeyError path would inflate it with a client's stale tags and
        # break its use as a dead-lettering leading indicator.
        record = mocker.patch.object(consumer_metrics, "record_client_nack")

        await self._drive(
            AckTracker(), ConsumeDurableEventsWithAcksRequest(nack_delivery_tags=[42])
        )

        record.assert_not_called()

    @pytest.mark.asyncio
    async def test_does_not_record_a_client_nack_metric_when_the_settle_fails(
        self, mocker
    ):
        # The counter has to mean "a message went back on a queue". A nack
        # that reached the broker and was refused -- the dead-channel case
        # that ends the stream -- put nothing back, so counting it would
        # inflate the dead-lettering leading indicator with exactly the
        # incidents where no message moved. A client nack reaches the broker
        # as a reject, so that is where the failure is injected.
        tracker = AckTracker()
        message = AsyncMock(spec=aio_pika.abc.AbstractIncomingMessage)
        message.delivery_tag = 1
        message.reject.side_effect = aio_pika.exceptions.ChannelInvalidStateError()
        tracker.track(message)
        record = mocker.patch.object(consumer_metrics, "record_client_nack")

        with pytest.raises(aio_pika.exceptions.ChannelInvalidStateError):
            await self._drive(
                tracker, ConsumeDurableEventsWithAcksRequest(nack_delivery_tags=[1])
            )

        record.assert_not_called()

    @pytest.mark.asyncio
    async def test_does_not_record_a_client_nack_metric_for_an_ack(self, mocker):
        tracker = AckTracker()
        settle_log = []
        tracker.track(_tracked_message(1, settle_log))
        record = mocker.patch.object(consumer_metrics, "record_client_nack")

        await self._drive(
            tracker, ConsumeDurableEventsWithAcksRequest(ack_delivery_tags=[1])
        )

        record.assert_not_called()


class TestBuildEventResponseFailure:
    """_build_event_response records a failure metric and re-raises on error."""

    def test_records_failure_and_reraises(self, mocker, mock_record_failure):
        # convert_to_event_proto raising (e.g. a malformed event body) must
        # record the failure metric and propagate the exception.
        mocker.patch.object(
            EventConsumerServicer,
            "_build_event_response",
            wraps=EventConsumerServicer._build_event_response,
        )
        mocker.patch.object(
            servicer_base, "convert_to_event_proto", side_effect=ValueError("bad event")
        )
        event_msg = EventMessage({"event_type": "x"})

        with pytest.raises(ValueError, match="bad event"):
            EventConsumerServicer._build_event_response(event_msg, MagicMock())

        mock_record_failure.assert_called_once_with(event_msg)


#: The handlers' "Received ..." request lines, by RPC. Each test below drives
#: the handler with filter groups that name ``FILTER_RESOURCE_ID`` and reads
#: only the line that handler writes.
_DURABLE_QUEUE_REQUEST_LOGS = {
    "CreateDurableQueue": (
        install_create_durable_queue,
        lambda: CreateDurableQueueRequest(
            queue_id=VALID_QUEUE_ID, filter_groups=[proto_filter_group("e1")]
        ),
        "Received create durable queue request",
    ),
    "UpdateDurableQueue": (
        install_update_durable_queue,
        lambda: UpdateDurableQueueRequest(
            queue_id=VALID_QUEUE_ID,
            current_filter_groups=[proto_filter_group("e1")],
            new_filter_groups=[proto_filter_group("e2")],
        ),
        "Received update durable queue request",
    ),
}


class TestDurableQueueRequestLogging:
    """
    The create and update handlers log a summary of the request, not the
    request itself.

    Interpolating the request renders protobuf text format, which prints every
    filter group and so every resource id -- the client's folder paths -- into
    an INFO line.
    """

    @pytest.fixture(params=sorted(_DURABLE_QUEUE_REQUEST_LOGS))
    def request_records(self, request, servicer, mock_context, mocker, caplog):
        install, build_request, prefix = _DURABLE_QUEUE_REQUEST_LOGS[request.param]
        handler = getattr(servicer, request.param)

        async def _run():
            install(mocker)
            with caplog.at_level(logging.INFO, logger=servicer_module.logger.name):
                await handler(build_request(), mock_context)
            return [r for r in caplog.records if r.getMessage().startswith(prefix)]

        return _run

    @pytest.mark.asyncio
    async def test_the_line_is_emitted(self, request_records):
        # Guards the assertion below: an empty capture would make it vacuous.
        records = await request_records()

        assert records != []

    @pytest.mark.asyncio
    async def test_the_line_does_not_name_a_resource(self, request_records):
        records = await request_records()

        assert [r for r in records if FILTER_RESOURCE_ID in str(r.__dict__)] == []

    @pytest.mark.asyncio
    async def test_the_line_names_the_queue(self, request_records):
        records = await request_records()

        assert all(f"queue {VALID_QUEUE_ID}" in r.getMessage() for r in records)


class TestUpdateDurableQueue:
    """
    The handler passes the queue id, the new filter groups and, with the
    RabbitMQ management API switch off (the default), the client's current
    filter groups on; the update diffs the two. With the switch on, the
    current filter groups are ignored, because the update diffs against the
    bindings the broker reports: they are neither converted nor passed on.
    """

    @pytest.fixture
    def update_queue(self, mocker):
        return mocker.patch.object(DurableQueueConsumer, "update_queue")

    @pytest.mark.asyncio
    async def test_passes_the_id_and_both_filter_sets(
        self, servicer, mock_context, update_queue
    ):
        request = UpdateDurableQueueRequest(
            queue_id=VALID_QUEUE_ID,
            current_filter_groups=[proto_filter_group("e1")],
            new_filter_groups=[proto_filter_group("e2")],
        )

        await servicer.UpdateDurableQueue(request, mock_context)

        update_queue.assert_awaited_once_with(
            VALID_QUEUE_ID,
            servicer_module.convert_to_models(request.new_filter_groups),
            current_filter_groups=servicer_module.convert_to_models(
                request.current_filter_groups
            ),
        )

    @pytest.mark.asyncio
    async def test_accepts_an_empty_current_filter_set(
        self, servicer, mock_context, update_queue
    ):
        # As before 1.13: an empty current set is accepted, and the update
        # then unbinds nothing.
        request = UpdateDurableQueueRequest(
            queue_id=VALID_QUEUE_ID, new_filter_groups=[proto_filter_group("e2")]
        )

        await servicer.UpdateDurableQueue(request, mock_context)

        assert update_queue.await_args.kwargs == {"current_filter_groups": []}

    @pytest.mark.asyncio
    async def test_a_malformed_current_filter_set_is_invalid_argument(
        self, servicer, mock_context, update_queue
    ):
        request = UpdateDurableQueueRequest(
            queue_id=VALID_QUEUE_ID,
            current_filter_groups=[_MALFORMED_PROTO_GROUP],
            new_filter_groups=[proto_filter_group("e2")],
        )

        with pytest.raises(UnprocessableError) as exc_info:
            await servicer.UpdateDurableQueue(request, mock_context)

        assert (
            ErrorDetails(exc_info.value).grpc_code == grpc.StatusCode.INVALID_ARGUMENT
        )

    @pytest.mark.asyncio
    async def test_a_malformed_current_filter_set_never_reaches_update_queue(
        self, servicer, mock_context, update_queue
    ):
        request = UpdateDurableQueueRequest(
            queue_id=VALID_QUEUE_ID,
            current_filter_groups=[_MALFORMED_PROTO_GROUP],
            new_filter_groups=[proto_filter_group("e2")],
        )

        with pytest.raises(UnprocessableError):
            await servicer.UpdateDurableQueue(request, mock_context)

        update_queue.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_the_response(self, servicer, mock_context, update_queue):
        request = UpdateDurableQueueRequest(
            queue_id=VALID_QUEUE_ID, new_filter_groups=[proto_filter_group("e2")]
        )

        response = await servicer.UpdateDurableQueue(request, mock_context)

        assert isinstance(response, UpdateDurableQueueResponse)

    @pytest.mark.asyncio
    async def test_logs_how_many_groups_of_each_set_were_sent(
        self, servicer, mock_context, update_queue, caplog
    ):
        request = UpdateDurableQueueRequest(
            queue_id=VALID_QUEUE_ID,
            current_filter_groups=[proto_filter_group("e1")],
            new_filter_groups=[proto_filter_group("e2"), proto_filter_group("e3")],
        )

        with caplog.at_level(logging.INFO, logger=servicer_module.logger.name):
            await servicer.UpdateDurableQueue(request, mock_context)

        assert (
            f"Received update durable queue request for queue {VALID_QUEUE_ID}: "
            "2 new filter group(s), 1 current filter group(s)"
        ) in [record.getMessage() for record in caplog.records]


@pytest.mark.usefixtures("management_api_on")
class TestUpdateDurableQueueWithTheManagementApi:
    """
    With the management API switch on, the handler passes the queue id and
    the NEW filter groups on, and an empty current set: the client's
    ``current_filter_groups`` is ignored, because the update diffs against the
    bindings the broker reports.
    """

    @pytest.fixture
    def update_queue(self, mocker):
        return mocker.patch.object(DurableQueueConsumer, "update_queue")

    @pytest.mark.asyncio
    async def test_passes_the_id_and_the_new_filter_groups(
        self, servicer, mock_context, update_queue
    ):
        request = UpdateDurableQueueRequest(
            queue_id=VALID_QUEUE_ID, new_filter_groups=[proto_filter_group("e2")]
        )

        await servicer.UpdateDurableQueue(request, mock_context)

        update_queue.assert_awaited_once_with(
            VALID_QUEUE_ID,
            servicer_module.convert_to_models(request.new_filter_groups),
            current_filter_groups=[],
        )

    @pytest.mark.asyncio
    async def test_a_supplied_current_filter_set_changes_nothing_passed_on(
        self, servicer, mock_context, update_queue
    ):
        # A wrong current set -- one naming filters the queue never had -- is
        # the case that matters: with the switch off it drives the diff.
        new_groups = [proto_filter_group("e2")]
        without_current = UpdateDurableQueueRequest(
            queue_id=VALID_QUEUE_ID, new_filter_groups=new_groups
        )
        with_wrong_current = UpdateDurableQueueRequest(
            queue_id=VALID_QUEUE_ID,
            current_filter_groups=[proto_filter_group("never.bound")],
            new_filter_groups=new_groups,
        )

        await servicer.UpdateDurableQueue(without_current, mock_context)
        await servicer.UpdateDurableQueue(with_wrong_current, mock_context)

        first, second = update_queue.await_args_list
        assert first == second

    @pytest.mark.asyncio
    async def test_a_malformed_current_filter_set_is_ignored(
        self, servicer, mock_context, update_queue
    ):
        # As in 1.13: with the switch on the set is not converted, so it is
        # not validated either.
        request = UpdateDurableQueueRequest(
            queue_id=VALID_QUEUE_ID,
            current_filter_groups=[_MALFORMED_PROTO_GROUP],
            new_filter_groups=[proto_filter_group("e2")],
        )

        await servicer.UpdateDurableQueue(request, mock_context)

        update_queue.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_logs_how_many_ignored_current_groups_were_sent(
        self, servicer, mock_context, update_queue, caplog
    ):
        # The count is how an operator spots clients sending the field to a
        # deployment that ignores it.
        request = UpdateDurableQueueRequest(
            queue_id=VALID_QUEUE_ID,
            current_filter_groups=[proto_filter_group("e1")],
            new_filter_groups=[proto_filter_group("e2"), proto_filter_group("e3")],
        )

        with caplog.at_level(logging.INFO, logger=servicer_module.logger.name):
            await servicer.UpdateDurableQueue(request, mock_context)

        assert (
            f"Received update durable queue request for queue {VALID_QUEUE_ID}: "
            "2 new filter group(s), 1 current filter group(s) (ignored)"
        ) in [record.getMessage() for record in caplog.records]


@pytest.mark.asyncio
class TestConsumeDurableEventsSpanEvents:
    """
    With tracing on, each response the consume stream sends adds a span event
    that carries its event count, their published types and its size, and
    nothing of an event's body, resource path or principal.
    """

    @pytest.fixture
    def streamed(self, recorded_spans, servicer, mock_context, mocker):
        """
        Stream ``SENTINEL_EVENT`` through the RPC to completion; return the
        responses sent and the span exporter.
        """

        async def _sentinel_events(_queue_id):
            yield EventMessage(copy.deepcopy(SENTINEL_EVENT))

        async def _run():
            mocker.patch.object(capacity_guard, "raise_if_at_capacity")
            mocker.patch.object(servicer_module, "authenticate")
            mocker.patch.object(
                DurableQueueConsumer, "consume", side_effect=_sentinel_events
            )
            responses = [
                r
                async for r in servicer.ConsumeDurableEvents(
                    ConsumeDurableEventsRequest(queue_id=VALID_QUEUE_ID),
                    mock_context,
                )
            ]
            return responses, recorded_spans

        return _run

    async def test_the_response_reports_its_event_count(self, streamed):
        _, exporter = await streamed()

        [event] = streamed_event_attributes(exporter)
        assert event["event_count"] == 1

    async def test_the_response_names_the_published_type(self, streamed):
        _, exporter = await streamed()

        [event] = streamed_event_attributes(exporter)
        assert event["event_types"] == (SENTINEL_EVENT_TYPE,)

    async def test_the_response_reports_its_size(self, streamed):
        [response], exporter = await streamed()

        [event] = streamed_event_attributes(exporter)
        assert event["response_bytes"] == response.ByteSize()

    async def test_no_span_event_carries_the_body_path_or_principal(self, streamed):
        _, exporter = await streamed()

        assert not carries_any(span_event_values(exporter), SENTINELS)

    async def test_the_response_still_carries_the_event(self, streamed):
        # The span leaves the event out; the client still receives all of it.
        [response], _ = await streamed()

        assert response.events[0].principal_identity == SENTINEL_PRINCIPAL

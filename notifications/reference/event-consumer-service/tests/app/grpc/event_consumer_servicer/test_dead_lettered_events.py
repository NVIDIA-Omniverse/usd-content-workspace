# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
ManageDeadLetteredEvents: what the browse streams, how each action is dispatched
and reported, and the background delivery-limit check a session runs.
"""

import asyncio
import datetime
import json

import aio_pika
import pytest
from unittest.mock import AsyncMock, MagicMock

from app.grpc import dead_lettered_events_rpc
from app.grpc.event_consumer_servicer import (
    EventConsumerServicer,
)
from app.lib.permissions import permissions
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.dead_letter import DecodedDeadLetter
from app.lib.rabbitmq.dead_letter_actions import (
    REPLAY_REFUSED_DETAIL,
    ActionResult,
    ActionStatus,
    ReplayResult,
    ReplayStatus,
)
from app.lib.rabbitmq.dead_letter_consumer import DeadLetterConsumer
from notification_common.errors.errors import (
    AuthenticationError,
    ChannelNotAvailableError,
)
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ManageDeadLetteredEventsRequest,
    ManageDeadLetteredEventsResponse,
)
from tests.app.grpc.event_consumer_servicer.rpcs import (
    ACTION,
    OUTCOME,
    drive_manage_dead_lettered_events,
    install_manage_dead_lettered_events,
)

_DEAD_LETTERED_EVENT = ManageDeadLetteredEventsResponse.DeadLetteredEvent
_PROBLEM = _DEAD_LETTERED_EVENT.UndecodableBody.Problem


#: The dead-letter time every record below carries, unless a test drops it.
_DEAD_LETTERED_AT = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)

#: The body size a placeholder record reports.
_UNDECODABLE_BODY_SIZE = 4321


def _placeholder_record(**overrides) -> DecodedDeadLetter:
    """
    A decoded dead letter whose body could not be decoded, shaped as the
    real decode builds it: header fields set, body-derived fields empty.
    """
    fields = dict(
        reason="REASON_EXPIRED",
        origin_queue="event-queue:origin",
        delivery_count=2,
        dead_lettered_at=_DEAD_LETTERED_AT,
        original_routing_keys=["events.foo"],
        event_type="",
        resource_id="",
        principal_identity="",
        body_size_bytes=_UNDECODABLE_BODY_SIZE,
        undecodable_problem="PROBLEM_NOT_JSON",
        message={},
        delivery_tag=4,
    )
    fields.update(overrides)
    return DecodedDeadLetter(**fields)


def _decodable_record() -> DecodedDeadLetter:
    message = {
        "event_type": "asset.updated",
        "resource_id": "resource-1",
        "principal_identity": "user-1",
        "message": {"key": "value"},
    }
    return DecodedDeadLetter(
        reason="REASON_DELIVERY_LIMIT",
        origin_queue="event-queue:origin",
        delivery_count=3,
        dead_lettered_at=_DEAD_LETTERED_AT,
        original_routing_keys=["events.foo"],
        event_type="asset.updated",
        resource_id="resource-1",
        principal_identity="user-1",
        body_size_bytes=len(json.dumps(message)),
        undecodable_problem=None,
        message=message,
        delivery_tag=5,
    )


async def _stream_dead_letters(*records):
    """Run ``_stream_dead_letters`` over ``records``; return the entries."""

    async def _generator():
        for record in records:
            yield record

    return [
        response.dead_lettered_event
        async for response in EventConsumerServicer._stream_dead_letters(_generator())
    ]


class TestStreamDeadLetters:
    """
    A dead letter whose body could not be decoded is streamed as an entry
    carrying ``undecodable_body`` in place of the event, with the same
    metadata and tag as any other entry.
    """

    @pytest.mark.asyncio
    async def test_a_placeholder_carries_no_event(self):
        [entry] = await _stream_dead_letters(_placeholder_record())

        assert not entry.HasField("event")

    @pytest.mark.asyncio
    async def test_a_placeholder_carries_undecodable_body(self):
        [entry] = await _stream_dead_letters(_placeholder_record())

        assert entry.HasField("undecodable_body")

    @pytest.mark.asyncio
    async def test_a_placeholder_reports_the_body_size(self):
        [entry] = await _stream_dead_letters(_placeholder_record())

        assert entry.undecodable_body.size_bytes == _UNDECODABLE_BODY_SIZE

    @pytest.mark.asyncio
    @pytest.mark.parametrize("problem_name", _PROBLEM.keys())
    async def test_a_placeholder_reports_the_problem(self, problem_name):
        # Every value of the proto enum round-trips by name, so no problem
        # name the decode can produce ends the stream at the lookup.
        record = _placeholder_record(undecodable_problem=problem_name)

        [entry] = await _stream_dead_letters(record)

        assert entry.undecodable_body.problem == _PROBLEM.Value(problem_name)

    @pytest.mark.asyncio
    async def test_a_placeholder_has_an_empty_resource_id(self):
        [entry] = await _stream_dead_letters(_placeholder_record())

        assert entry.resource_id == ""

    @pytest.mark.asyncio
    async def test_a_placeholder_carries_the_reason(self):
        [entry] = await _stream_dead_letters(_placeholder_record())

        assert entry.reason == _DEAD_LETTERED_EVENT.Reason.REASON_EXPIRED

    @pytest.mark.asyncio
    async def test_a_placeholder_carries_the_origin_queue(self):
        [entry] = await _stream_dead_letters(_placeholder_record())

        assert entry.origin_queue == "event-queue:origin"

    @pytest.mark.asyncio
    async def test_a_placeholder_carries_the_delivery_count(self):
        [entry] = await _stream_dead_letters(_placeholder_record())

        assert entry.delivery_count == 2

    @pytest.mark.asyncio
    async def test_a_placeholder_carries_the_delivery_tag(self):
        [entry] = await _stream_dead_letters(_placeholder_record())

        assert entry.delivery_tag == 4

    @pytest.mark.asyncio
    async def test_a_placeholder_carries_the_dead_lettered_at_timestamp(self):
        [entry] = await _stream_dead_letters(_placeholder_record())

        assert (
            entry.dead_lettered_at.ToDatetime(tzinfo=datetime.timezone.utc)
            == _DEAD_LETTERED_AT
        )

    @pytest.mark.asyncio
    async def test_a_placeholder_is_never_converted_to_an_event(self, mocker):
        convert = mocker.patch.object(
            dead_lettered_events_rpc, "convert_to_event_proto"
        )

        await _stream_dead_letters(_placeholder_record())

        convert.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_direct_dlx_placeholder_has_no_dead_lettered_at(self):
        # A message published straight to the dead-letter exchange has no
        # x-death, so the decode leaves its time unset.
        record = _placeholder_record(
            reason="REASON_UNSPECIFIED", origin_queue="", dead_lettered_at=None
        )

        [entry] = await _stream_dead_letters(record)

        assert not entry.HasField("dead_lettered_at")

    @pytest.mark.asyncio
    async def test_a_decodable_record_carries_no_undecodable_body(self):
        [entry] = await _stream_dead_letters(_decodable_record())

        assert not entry.HasField("undecodable_body")

    @pytest.mark.asyncio
    async def test_a_decodable_record_still_carries_its_event(self):
        [entry] = await _stream_dead_letters(_decodable_record())

        assert entry.event.event_type == "asset.updated"

    @pytest.mark.asyncio
    async def test_a_decodable_record_still_carries_its_resource_id(self):
        [entry] = await _stream_dead_letters(_decodable_record())

        assert entry.resource_id == "resource-1"

    @pytest.mark.asyncio
    async def test_the_stream_goes_on_past_a_placeholder(self):
        entries = await _stream_dead_letters(_placeholder_record(), _decodable_record())

        assert [entry.HasField("event") for entry in entries] == [False, True]


class TestOriginQueueForTag:
    """REPLAY recovers the origin queue from the tracker's per-tag cache."""

    def test_returns_cached_origin_queue(self):
        tracker = AckTracker()
        message = MagicMock()
        message.delivery_tag = 7
        tag = tracker.track(message)
        tracker.describe_dead_letter(tag, "origin-queue", replayable=True)

        result = EventConsumerServicer._origin_queue_for_tag(tracker, 7)

        assert result == "origin-queue"

    def test_returns_none_for_unknown_tag(self):
        tracker = AckTracker()

        result = EventConsumerServicer._origin_queue_for_tag(tracker, 999)

        assert result is None

    def test_does_not_redecode_the_message(self, mocker):
        # The re-decode is gone: _origin_queue_for_tag must read the cache, not
        # call decode_dead_lettered_message. The symbol is no longer imported in
        # the servicer module, so patch it on its defining module and assert it
        # is never invoked.
        decode = mocker.patch(
            "app.lib.rabbitmq.dead_letter.decode_dead_lettered_message"
        )
        tracker = AckTracker()
        message = MagicMock()
        message.delivery_tag = 7
        tag = tracker.track(message)
        tracker.describe_dead_letter(tag, "origin-queue", replayable=True)

        EventConsumerServicer._origin_queue_for_tag(tracker, 7)

        decode.assert_not_called()


def _action_entry(
    delivery_tag: int, action
) -> "ManageDeadLetteredEventsRequest.ActionEntry":
    return ManageDeadLetteredEventsRequest.ActionEntry(
        delivery_tag=delivery_tag, action=action
    )


class TestDispatchDeadLetterActionOutcomeMap:
    """The ActionStatus -> Outcome map is explicit and total."""

    @pytest.mark.asyncio
    async def test_discarded_maps_to_discarded_outcome(self, mocker):
        mocker.patch.object(
            DeadLetterConsumer,
            "discard",
            return_value=ActionResult(status=ActionStatus.DISCARDED, delivery_tag=3),
        )
        entry = _action_entry(3, ACTION.ACTION_DISCARD)

        response = await EventConsumerServicer._dispatch_dead_letter_action(
            entry, MagicMock(), AckTracker(), ACTION
        )

        assert response.action_outcome.outcome == OUTCOME.OUTCOME_DISCARDED

    @pytest.mark.asyncio
    async def test_left_maps_to_left_outcome(self, mocker):
        mocker.patch.object(
            DeadLetterConsumer,
            "leave",
            return_value=ActionResult(status=ActionStatus.LEFT, delivery_tag=4),
        )
        entry = _action_entry(4, ACTION.ACTION_LEAVE)

        response = await EventConsumerServicer._dispatch_dead_letter_action(
            entry, MagicMock(), AckTracker(), ACTION
        )

        assert response.action_outcome.outcome == OUTCOME.OUTCOME_LEFT

    @pytest.mark.asyncio
    async def test_unknown_tag_yields_no_response(self, mocker):
        mocker.patch.object(
            DeadLetterConsumer,
            "discard",
            return_value=ActionResult(
                status=ActionStatus.UNKNOWN_TAG, delivery_tag=5, detail="gone"
            ),
        )
        entry = _action_entry(5, ACTION.ACTION_DISCARD)

        response = await EventConsumerServicer._dispatch_dead_letter_action(
            entry, MagicMock(), AckTracker(), ACTION
        )

        assert response is None

    @pytest.mark.asyncio
    async def test_unmapped_status_raises_key_error(self, mocker):
        # Regression guard: a future ActionStatus member reaching the map must
        # fail loudly (KeyError) rather than silently mapping to LEFT, which is
        # what the old bare-else did. Simulate a handler returning a status that
        # is not in _ACTION_STATUS_TO_OUTCOME and is not UNKNOWN_TAG.
        unmapped = MagicMock()  # stands in for a future, unmapped ActionStatus
        mocker.patch.object(
            DeadLetterConsumer,
            "discard",
            return_value=ActionResult(status=unmapped, delivery_tag=6),
        )
        entry = _action_entry(6, ACTION.ACTION_DISCARD)

        with pytest.raises(KeyError):
            await EventConsumerServicer._dispatch_dead_letter_action(
                entry, MagicMock(), AckTracker(), ACTION
            )

    @pytest.fixture
    def refused_replay(self, mocker):
        """A REPLAY whose handler reports a refusal, for a tag the session holds."""
        mocker.patch.object(
            DeadLetterConsumer,
            "replay",
            return_value=ReplayResult(
                status=ReplayStatus.REPLAY_REFUSED,
                origin_queue="origin-queue",
                detail=REPLAY_REFUSED_DETAIL,
            ),
        )
        tracker = AckTracker()
        message = MagicMock()
        message.delivery_tag = 8
        tag = tracker.track(message)
        tracker.describe_dead_letter(tag, "origin-queue", replayable=False)
        return tracker

    @pytest.mark.asyncio
    async def test_replay_refused_maps_to_replay_refused_outcome(self, refused_replay):
        entry = _action_entry(8, ACTION.ACTION_REPLAY)

        response = await EventConsumerServicer._dispatch_dead_letter_action(
            entry, MagicMock(), refused_replay, ACTION
        )

        assert response.action_outcome.outcome == OUTCOME.OUTCOME_REPLAY_REFUSED

    @pytest.mark.asyncio
    async def test_replay_refused_carries_the_detail(self, refused_replay):
        entry = _action_entry(8, ACTION.ACTION_REPLAY)

        response = await EventConsumerServicer._dispatch_dead_letter_action(
            entry, MagicMock(), refused_replay, ACTION
        )

        assert response.action_outcome.detail == REPLAY_REFUSED_DETAIL


class TestDispatchDeadLetterActionReplayRefused:
    """
    A REPLAY of a placeholder runs the real refusal end to end and reports
    it, for a dead letter with no x-death, whose origin queue is cached as an
    empty string. The mapping for an ordinary origin queue is pinned in
    ``TestDispatchDeadLetterActionOutcomeMap``.
    """

    @pytest.mark.asyncio
    async def test_yields_a_replay_refused_outcome_for_a_direct_dlx_publish(self):
        # An empty origin queue must not read as an unknown tag: that would
        # skip the REPLAY with no outcome, leaving the operator nothing to see.
        tracker = AckTracker()
        message = AsyncMock(spec=aio_pika.abc.AbstractIncomingMessage)
        message.delivery_tag = 8
        tag = tracker.track(message)
        tracker.describe_dead_letter(tag, "", replayable=False)
        entry = _action_entry(8, ACTION.ACTION_REPLAY)

        response = await EventConsumerServicer._dispatch_dead_letter_action(
            entry, MagicMock(), tracker, ACTION
        )

        assert response.action_outcome.outcome == OUTCOME.OUTCOME_REPLAY_REFUSED

    @pytest.mark.asyncio
    async def test_settles_nothing(self):
        tracker = AckTracker()
        message = AsyncMock(spec=aio_pika.abc.AbstractIncomingMessage)
        message.delivery_tag = 8
        tag = tracker.track(message)
        tracker.describe_dead_letter(tag, "", replayable=False)
        entry = _action_entry(8, ACTION.ACTION_REPLAY)

        await EventConsumerServicer._dispatch_dead_letter_action(
            entry, MagicMock(), tracker, ACTION
        )

        assert message.ack.await_count + message.nack.await_count == 0


class TestDispatchDeadLetterActionReplayUnknownTag:
    """REPLAY for a tag with no cached origin queue is skipped (no response)."""

    @pytest.mark.asyncio
    async def test_replay_unknown_tag_returns_none(self, mocker):
        # The tracker has nothing cached for this tag, so _origin_queue_for_tag
        # returns None and the REPLAY is skipped without calling replay().
        replay = mocker.patch.object(DeadLetterConsumer, "replay")
        entry = _action_entry(99, ACTION.ACTION_REPLAY)

        response = await EventConsumerServicer._dispatch_dead_letter_action(
            entry, MagicMock(), AckTracker(), ACTION
        )

        assert response is None
        replay.assert_not_called()


class TestDispatchDeadLetterActionUnspecified:
    """An unspecified / unknown action is logged and skipped (no response)."""

    @pytest.mark.asyncio
    async def test_unspecified_action_returns_none(self, mocker):
        # ACTION_UNSPECIFIED (the proto default, value 0) hits neither REPLAY,
        # DISCARD, nor LEAVE: the else branch logs and returns None.
        discard = mocker.patch.object(DeadLetterConsumer, "discard")
        leave = mocker.patch.object(DeadLetterConsumer, "leave")
        entry = _action_entry(7, ACTION.ACTION_UNSPECIFIED)

        response = await EventConsumerServicer._dispatch_dead_letter_action(
            entry, MagicMock(), AckTracker(), ACTION
        )

        assert response is None
        discard.assert_not_called()
        leave.assert_not_called()


# Bounds every wait in the delivery-limit-check tests below. Each wait ends on
# an event the test owns within a few loop passes; this only turns a hang into
# a failure.
_LIMIT_CHECK_HANG_GUARD_S = 30.0


class _BlockingLimitCheck:
    """
    A delivery-limit check that never finishes on its own, so the only way it
    ends is the session cancelling it. ``started`` is set once it runs, and
    ``cancelled`` once it is cancelled.
    """

    def __init__(self):
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def run(self):
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


async def _requests_after(event):
    """A client stream that sends nothing and half-closes once ``event`` is set."""
    await event.wait()
    return
    yield  # pragma: no cover - makes this a valid async generator


class TestManageDeadLetteredEventsDeliveryLimitCheck:
    """
    A browse session starts the warn-only delivery-limit check in the
    background once the caller is permitted, and cancels it when the session
    ends, however it ends. The check itself is pinned in
    ``tests/app/lib/rabbitmq/test_dead_letter_limit_check.py``.
    """

    @pytest.fixture
    def blocking_check(self, delivery_limit_check):
        check = _BlockingLimitCheck()
        delivery_limit_check.side_effect = check.run
        return check

    @pytest.mark.asyncio
    async def test_the_check_is_started_when_a_session_opens(
        self, servicer, mock_context, mocker, delivery_limit_check
    ):
        install_manage_dead_lettered_events(mocker)

        await drive_manage_dead_lettered_events(servicer, mock_context)

        delivery_limit_check.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_a_refused_caller_starts_no_check(
        self, servicer, mock_context, mocker, delivery_limit_check
    ):
        install_manage_dead_lettered_events(mocker)
        mocker.patch.object(
            permissions,
            "raise_if_cant_inspect_and_replay_all_dlq",
            side_effect=AuthenticationError("denied"),
        )

        with pytest.raises(AuthenticationError):
            await drive_manage_dead_lettered_events(servicer, mock_context)

        delivery_limit_check.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_check_is_cancelled_when_the_session_ends(
        self, servicer, mock_context, mocker, blocking_check
    ):
        install_manage_dead_lettered_events(mocker)

        responses = [
            r
            async for r in servicer.ManageDeadLetteredEvents(
                _requests_after(blocking_check.started), mock_context
            )
        ]

        await asyncio.wait_for(
            blocking_check.cancelled.wait(), _LIMIT_CHECK_HANG_GUARD_S
        )
        assert responses == []

    @pytest.mark.asyncio
    async def test_the_check_is_cancelled_when_the_client_cancels(
        self, servicer, mock_context, mocker, blocking_check
    ):
        # gRPC cancels the handler's task when the client goes away.
        install_manage_dead_lettered_events(mocker)
        stream = servicer.ManageDeadLetteredEvents(
            _requests_after(asyncio.Event()), mock_context
        )
        handler = asyncio.create_task(anext(stream, None))
        await asyncio.wait_for(blocking_check.started.wait(), _LIMIT_CHECK_HANG_GUARD_S)

        handler.cancel()

        await asyncio.wait_for(
            blocking_check.cancelled.wait(), _LIMIT_CHECK_HANG_GUARD_S
        )

    @pytest.mark.asyncio
    async def test_the_check_is_cancelled_when_the_browse_fails(
        self, servicer, mock_context, mocker, blocking_check
    ):
        install_manage_dead_lettered_events(mocker)

        async def _failing_browse():
            await blocking_check.started.wait()
            raise ChannelNotAvailableError()

        mocker.patch.object(DeadLetterConsumer, "browse", side_effect=_failing_browse)

        with pytest.raises(ChannelNotAvailableError):
            await drive_manage_dead_lettered_events(servicer, mock_context)

        await asyncio.wait_for(
            blocking_check.cancelled.wait(), _LIMIT_CHECK_HANG_GUARD_S
        )

    @pytest.mark.asyncio
    async def test_a_check_that_never_finishes_does_not_hold_up_the_session(
        self, servicer, mock_context, mocker, blocking_check
    ):
        # The session runs and ends without waiting for the check.
        install_manage_dead_lettered_events(mocker)

        responses = await asyncio.wait_for(
            drive_manage_dead_lettered_events(servicer, mock_context),
            _LIMIT_CHECK_HANG_GUARD_S,
        )

        assert responses == []

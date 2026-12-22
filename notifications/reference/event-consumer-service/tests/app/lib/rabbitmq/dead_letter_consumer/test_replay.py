# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for the dead-letter replay logic.

Covers the per-tag REPLAY action on ``DeadLetterConsumer``. These exercise the
logic at the RabbitMQ layer: a real ``AckTracker`` holds the (mock)
dead-lettered message, and the channel / default-exchange publish /
publisher-confirm boundary is hand-faked. No gRPC server is spun up (that is the
integration Subtask).
"""

import logging
from types import SimpleNamespace

import pytest

from app.lib.rabbitmq import dead_letter_consumer
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.dead_letter_actions import (
    REPLAY_REFUSED_DETAIL,
    REPLAY_UNCONFIRMED_DETAIL,
    ActionStatus,
    ReplayStatus,
)
from app.lib.rabbitmq.dead_letter_consumer import DeadLetterConsumer
from tests.app.lib.rabbitmq.dead_letter_consumer.samples import undecodable_dead_letter
from tests.fixtures.exception_text import record_text
from tests.fixtures.publish_confirmations import (
    broker_nack,
    publish_confirmed,
    publish_error,
    publish_returned,
)

#: The text of a republish failure; it must reach the log but not the client.
_INTERNAL_FAILURE_TEXT = "channel faulted on amqp://internal-host:5672"
_DEAD_LETTER_LOGGER = dead_letter_consumer.logger.name


#: The default settlement of a ``_FakeDefaultExchange`` publish: a confirm.
_CONFIRMED = object()


class _FakeDefaultExchange:
    """
    Records publishes to the channel's default exchange.

    ``on_publish`` is an optional hook invoked inside the awaited publish (after
    args are captured, before the publish resolves) so a test can observe the
    confirm-then-ack ordering or inject a publish failure. ``settles_with`` is
    what the publish returns when the hook does not raise; it defaults to the
    ``Basic.Ack`` of a confirmed publish (see
    ``tests/fixtures/publish_confirmations.py`` for the other shapes).
    """

    def __init__(self, on_publish=None, settles_with=_CONFIRMED):
        self.publish_calls = []
        self._on_publish = on_publish
        self._settles_with = (
            publish_confirmed() if settles_with is _CONFIRMED else settles_with
        )

    async def publish(self, message, routing_key=None, mandatory=None):
        self.publish_calls.append(
            {
                "message": message,
                "routing_key": routing_key,
                "mandatory": mandatory,
            }
        )
        if self._on_publish is not None:
            self._on_publish()
        return self._settles_with


class _FakeChannel:
    """A channel exposing only the ``default_exchange`` REPLAY republishes on."""

    def __init__(self, default_exchange):
        self.default_exchange = default_exchange


class TestReplayHappyPath:
    """
    How REPLAY republishes, and that it acks only once the publish settles.
    The status and the ack itself are pinned in ``TestReplayPublishSettlement``.
    """

    @pytest.mark.asyncio
    async def test_publishes_with_origin_queue_routing_key(
        self, make_dead_lettered_message
    ):
        message = make_dead_lettered_message(queue="origin-queue", delivery_tag=5)
        tracker = AckTracker()
        tracker.track(message)
        exchange = _FakeDefaultExchange()
        channel = _FakeChannel(exchange)

        await DeadLetterConsumer.replay(channel, tracker, 5, "origin-queue")

        assert exchange.publish_calls[0]["routing_key"] == "origin-queue"

    @pytest.mark.asyncio
    async def test_publishes_with_mandatory_true(self, make_dead_lettered_message):
        message = make_dead_lettered_message(delivery_tag=5)
        tracker = AckTracker()
        tracker.track(message)
        exchange = _FakeDefaultExchange()
        channel = _FakeChannel(exchange)

        await DeadLetterConsumer.replay(channel, tracker, 5, "origin-queue")

        assert exchange.publish_calls[0]["mandatory"] is True

    @pytest.mark.asyncio
    async def test_publishes_original_body_bytes(self, make_dead_lettered_message):
        message = make_dead_lettered_message(delivery_tag=5)
        tracker = AckTracker()
        tracker.track(message)
        exchange = _FakeDefaultExchange()
        channel = _FakeChannel(exchange)

        await DeadLetterConsumer.replay(channel, tracker, 5, "origin-queue")

        assert exchange.publish_calls[0]["message"].body == message.body

    @pytest.mark.asyncio
    async def test_acks_only_after_publish_confirmed(self, make_dead_lettered_message):
        message = make_dead_lettered_message(delivery_tag=5)
        tracker = AckTracker()
        tracker.track(message)
        ack_count_at_publish = []

        def _record_ack_state():
            # Captured inside the awaited publish: the DLQ copy must NOT be
            # acked yet (confirm-then-ack ordering).
            ack_count_at_publish.append(message.ack.await_count)

        exchange = _FakeDefaultExchange(on_publish=_record_ack_state)
        channel = _FakeChannel(exchange)

        await DeadLetterConsumer.replay(channel, tracker, 5, "origin-queue")

        assert ack_count_at_publish == [0]


class TestReplayPublishFailure:
    """
    A raised republish failure is reported to the client by its class only,
    and logged at ERROR with its traceback's frames and class, never its
    text. Its status and the DLQ copy's fate are pinned, for
    every settlement shape, in ``TestReplayPublishSettlement``.
    """

    @pytest.fixture
    def failed_replay(self, make_dead_lettered_message, caplog):
        """Replay a message whose republish raises; return the result."""

        async def _run():
            tracker = AckTracker()
            tracker.track(make_dead_lettered_message(delivery_tag=5))

            def _fail():
                raise RuntimeError(_INTERNAL_FAILURE_TEXT)

            channel = _FakeChannel(_FakeDefaultExchange(on_publish=_fail))
            with caplog.at_level(logging.ERROR, logger=_DEAD_LETTER_LOGGER):
                return await DeadLetterConsumer.replay(
                    channel, tracker, 5, "origin-queue"
                )

        return _run

    @pytest.mark.asyncio
    async def test_replay_failed_detail_names_the_exception_class(self, failed_replay):
        # The failure is reported, not silently swallowed.
        result = await failed_replay()

        assert "RuntimeError" in result.detail

    @pytest.mark.asyncio
    async def test_replay_failed_detail_omits_the_exception_text(self, failed_replay):
        # The detail is returned to the client; the exception text can carry
        # broker or connection internals.
        result = await failed_replay()

        assert _INTERNAL_FAILURE_TEXT not in result.detail

    @staticmethod
    def _failure_record(caplog):
        (record,) = [
            r
            for r in caplog.records
            if r.getMessage().startswith("REPLAY publish to origin queue")
        ]
        return record

    @pytest.mark.asyncio
    async def test_replay_failure_is_logged_at_error(self, failed_replay, caplog):
        await failed_replay()

        assert self._failure_record(caplog).levelno == logging.ERROR

    @pytest.mark.asyncio
    async def test_replay_failure_log_names_the_origin_queue(
        self, failed_replay, caplog
    ):
        await failed_replay()

        assert "'origin-queue'" in self._failure_record(caplog).getMessage()

    @pytest.mark.asyncio
    async def test_replay_failure_log_keeps_the_frames(self, failed_replay, caplog):
        await failed_replay()

        assert "in replay" in self._failure_record(caplog).exc_text

    @pytest.mark.asyncio
    async def test_replay_failure_log_ends_with_the_exception_class(
        self, failed_replay, caplog
    ):
        await failed_replay()

        assert self._failure_record(caplog).exc_text.endswith("RuntimeError")

    @pytest.mark.asyncio
    async def test_replay_failure_log_omits_the_exception_text(
        self, failed_replay, caplog
    ):
        # The exception text can carry broker or connection internals.
        await failed_replay()

        assert _INTERNAL_FAILURE_TEXT not in record_text(self._failure_record(caplog))


class TestReplayOriginQueueDeleted:
    """
    SR-3.4: origin queue gone -> no loss + ORIGIN_QUEUE_DELETED reported.

    The browse channel does not raise on an unroutable mandatory publish: the
    broker's return resolves the publish with the returned message. The
    status and the DLQ copy's fate are pinned, for every settlement shape, in
    ``TestReplayPublishSettlement``; this class pins the queue name the result
    carries.
    """

    @pytest.mark.asyncio
    async def test_reports_the_missing_origin_queue_name(
        self, make_dead_lettered_message
    ):
        message = make_dead_lettered_message(delivery_tag=5)
        tracker = AckTracker()
        tracker.track(message)

        exchange = _FakeDefaultExchange(settles_with=publish_returned("gone-queue"))
        channel = _FakeChannel(exchange)

        result = await DeadLetterConsumer.replay(channel, tracker, 5, "gone-queue")

        assert result.origin_queue == "gone-queue"


def _raising(failure):
    """An ``on_publish`` hook that raises ``failure`` inside the publish."""

    def _raise():
        raise failure

    return _raise


#: Every way the republish can settle, with the status REPLAY must report.
#: Each entry builds the fake exchange that settles that way.
_PUBLISH_SETTLEMENTS = [
    pytest.param(
        lambda: _FakeDefaultExchange(settles_with=publish_confirmed()),
        ReplayStatus.REPLAYED,
        id="basic_ack",
    ),
    pytest.param(
        lambda: _FakeDefaultExchange(settles_with=publish_returned()),
        ReplayStatus.ORIGIN_QUEUE_DELETED,
        id="returned_message",
    ),
    pytest.param(
        lambda: _FakeDefaultExchange(on_publish=_raising(publish_error())),
        ReplayStatus.ORIGIN_QUEUE_DELETED,
        id="publish_error",
    ),
    pytest.param(
        lambda: _FakeDefaultExchange(on_publish=_raising(broker_nack())),
        ReplayStatus.REPLAY_FAILED,
        id="broker_nack",
    ),
    pytest.param(
        lambda: _FakeDefaultExchange(settles_with=None),
        ReplayStatus.REPLAY_FAILED,
        id="none",
    ),
    pytest.param(
        lambda: _FakeDefaultExchange(settles_with=object()),
        ReplayStatus.REPLAY_FAILED,
        id="unexpected_object",
    ),
    pytest.param(
        lambda: _FakeDefaultExchange(on_publish=_raising(RuntimeError("boom"))),
        ReplayStatus.REPLAY_FAILED,
        id="other_exception",
    ),
]

#: The same settlements less the one that confirms the republish.
_UNCONFIRMED_SETTLEMENTS = [
    param for param in _PUBLISH_SETTLEMENTS if param.id != "basic_ack"
]


@pytest.fixture
def replay_settled_by(make_dead_lettered_message):
    """
    REPLAY a decodable, replayable dead letter against a fake exchange.

    :returns: A callable taking the exchange factory and returning the
        result and the raw DLQ copy.
    """

    async def _run(make_exchange):
        message = make_dead_lettered_message(delivery_tag=5)
        tracker = AckTracker()
        DeadLetterConsumer._decode_and_track(message, tracker)
        channel = _FakeChannel(make_exchange())

        result = await DeadLetterConsumer.replay(channel, tracker, 5, "origin-queue")

        return SimpleNamespace(result=result, message=message)

    return _run


class TestReplayPublishSettlement:
    """
    REPLAY reads what the republish settled with. Only a ``Basic.Ack``
    confirms it; every other shape leaves the DLQ copy in place.

    The browse channel does not raise on an unroutable mandatory publish, so
    a REPLAY that took a plain return for success would ack the DLQ copy of a
    message the broker had just dropped.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("make_exchange, expected_status", _PUBLISH_SETTLEMENTS)
    async def test_reports_the_status_for_the_settlement(
        self, replay_settled_by, make_exchange, expected_status
    ):
        replayed = await replay_settled_by(make_exchange)

        assert replayed.result.status is expected_status

    @pytest.mark.asyncio
    async def test_a_basic_ack_acks_the_dlq_copy(self, replay_settled_by):
        replayed = await replay_settled_by(
            lambda: _FakeDefaultExchange(settles_with=publish_confirmed())
        )

        replayed.message.ack.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_basic_ack_does_not_nack_the_dlq_copy(self, replay_settled_by):
        replayed = await replay_settled_by(
            lambda: _FakeDefaultExchange(settles_with=publish_confirmed())
        )

        replayed.message.nack.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("make_exchange, _status", _UNCONFIRMED_SETTLEMENTS)
    async def test_an_unconfirmed_republish_does_not_ack_the_dlq_copy(
        self, replay_settled_by, make_exchange, _status
    ):
        replayed = await replay_settled_by(make_exchange)

        replayed.message.ack.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("make_exchange, _status", _UNCONFIRMED_SETTLEMENTS)
    async def test_an_unconfirmed_republish_nack_requeues_the_dlq_copy(
        self, replay_settled_by, make_exchange, _status
    ):
        replayed = await replay_settled_by(make_exchange)

        replayed.message.nack.assert_awaited_once_with(requeue=True)

    @pytest.mark.asyncio
    async def test_a_publish_nothing_confirmed_carries_the_unconfirmed_detail(
        self, replay_settled_by
    ):
        replayed = await replay_settled_by(
            lambda: _FakeDefaultExchange(settles_with=None)
        )

        assert replayed.result.detail == REPLAY_UNCONFIRMED_DETAIL

    @pytest.mark.asyncio
    async def test_a_broker_nack_names_its_class_in_the_detail(self, replay_settled_by):
        # A Nack is a failure the client may retry, not a missing queue.
        replayed = await replay_settled_by(
            lambda: _FakeDefaultExchange(on_publish=_raising(broker_nack()))
        )

        assert "DeliveryError" in replayed.result.detail


@pytest.fixture
def refused_replay(make_dead_lettered_message):
    """
    A dead letter whose body could not be decoded, tracked as the browse
    tracks it, plus a REPLAY runner that records every broker touch.

    The REPLAY is run against a channel whose publish would succeed, so a
    refusal that fell through to the republish would show as a publish and
    an ack rather than hiding behind a failure path.
    """
    message = undecodable_dead_letter(make_dead_lettered_message, delivery_tag=5)
    tracker = AckTracker()
    DeadLetterConsumer._decode_and_track(message, tracker)
    exchange = _FakeDefaultExchange()
    channel = _FakeChannel(exchange)

    async def _replay():
        return await DeadLetterConsumer.replay(channel, tracker, 5, "origin-queue")

    return SimpleNamespace(
        message=message, tracker=tracker, exchange=exchange, replay=_replay
    )


class TestReplayRefused:
    """
    REPLAY of a dead letter whose body could not be decoded is refused and
    settles nothing: the session keeps holding it under the same tag.
    """

    @pytest.mark.asyncio
    async def test_reports_replay_refused_status(self, refused_replay):
        result = await refused_replay.replay()

        assert result.status is ReplayStatus.REPLAY_REFUSED

    @pytest.mark.asyncio
    async def test_carries_the_fixed_detail(self, refused_replay):
        # Fixed text, so the detail the client receives can name neither the
        # body nor the parse error.
        result = await refused_replay.replay()

        assert result.detail == REPLAY_REFUSED_DETAIL

    @pytest.mark.asyncio
    async def test_carries_the_origin_queue(self, refused_replay):
        result = await refused_replay.replay()

        assert result.origin_queue == "origin-queue"

    @pytest.mark.asyncio
    async def test_does_not_republish(self, refused_replay):
        await refused_replay.replay()

        assert refused_replay.exchange.publish_calls == []

    @pytest.mark.asyncio
    async def test_does_not_ack_the_dlq_copy(self, refused_replay):
        await refused_replay.replay()

        refused_replay.message.ack.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_does_not_nack_the_dlq_copy(self, refused_replay):
        # A nack-requeue here would hand the message straight back to a
        # client that replays every entry, to be refused again in a loop.
        await refused_replay.replay()

        refused_replay.message.nack.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_tag_stays_tracked(self, refused_replay):
        await refused_replay.replay()

        assert refused_replay.tracker.get(5) is refused_replay.message

    @pytest.mark.asyncio
    async def test_a_second_replay_is_refused_again(self, refused_replay):
        await refused_replay.replay()

        result = await refused_replay.replay()

        assert result.status is ReplayStatus.REPLAY_REFUSED

    @pytest.mark.asyncio
    async def test_a_later_discard_of_the_same_tag_is_discarded(self, refused_replay):
        # What holding the delivery buys over LEAVE semantics: the operator's
        # natural next action still finds the tag.
        await refused_replay.replay()

        result = await DeadLetterConsumer.discard(refused_replay.tracker, 5)

        assert result.status is ActionStatus.DISCARDED

    @pytest.mark.asyncio
    async def test_a_later_discard_acks_the_dlq_copy(self, refused_replay):
        await refused_replay.replay()

        await DeadLetterConsumer.discard(refused_replay.tracker, 5)

        refused_replay.message.ack.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_refusal_reads_the_tracker_mark_not_the_body(
        self, make_dead_lettered_message
    ):
        # A decodable body tracked as not replayable is still refused: the
        # verdict is the one the browse recorded, never a second parse of the
        # body at REPLAY time.
        message = make_dead_lettered_message(delivery_tag=5)
        tracker = AckTracker()
        tracker.track(message)
        tracker.describe_dead_letter(5, "origin-queue", replayable=False)
        channel = _FakeChannel(_FakeDefaultExchange())

        result = await DeadLetterConsumer.replay(channel, tracker, 5, "origin-queue")

        assert result.status is ReplayStatus.REPLAY_REFUSED

    @pytest.mark.asyncio
    async def test_a_replayable_tag_on_the_same_tracker_still_replays(
        self, refused_replay, make_dead_lettered_message
    ):
        # The control arm: the refusal is per tag, not per session.
        decodable = make_dead_lettered_message(delivery_tag=6)
        DeadLetterConsumer._decode_and_track(decodable, refused_replay.tracker)
        channel = _FakeChannel(_FakeDefaultExchange())

        result = await DeadLetterConsumer.replay(
            channel, refused_replay.tracker, 6, "origin-queue"
        )

        assert result.status is ReplayStatus.REPLAYED

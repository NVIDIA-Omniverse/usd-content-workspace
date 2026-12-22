# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for the dead-letter consume logic: the browse setup, the DLQ lookup
and the decode-and-track step.

No gRPC server is spun up (that is the integration Subtask). The pure
``decode_dead_lettered_message`` decode is covered in
``tests/app/lib/rabbitmq/test_dead_letter.py``.
"""

from unittest.mock import AsyncMock

import aio_pika
import pytest
import pytest_asyncio
from notification_common.errors.errors import QueueNotFoundError

from app.config import settings as _settings_module
from app.lib.rabbitmq import dead_letter_consumer
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.dead_letter_consumer import DeadLetterConsumer
from tests.app.lib.rabbitmq.dead_letter_consumer.samples import undecodable_dead_letter
from tests.fixtures.pool_release import releases_of


class TestDecodeAndTrack:
    """
    The browse loop's track-then-decode step, for the cases the browse tests
    in ``TestBrowseWithClientAcksPastAnUndecodableBody`` in
    ``test_browse_with_client_acks.py`` do not reach: a dead
    letter with no ``x-death``, and a decode that raises. Tracking, the
    replayability mark and the cached origin queue of an ordinary dead letter
    are pinned there, through the real loop.
    """

    def test_caches_an_empty_origin_queue_when_there_is_no_x_death(
        self, make_dead_lettered_message
    ):
        # A message published straight to the dead-letter exchange has no
        # x-death. Its origin queue must be cached as "" rather than not at
        # all: a REPLAY of a tag with nothing cached is skipped as unknown,
        # so the operator would get no outcome instead of the refusal.
        message = undecodable_dead_letter(make_dead_lettered_message, delivery_tag=9)
        message.headers = {}
        tracker = AckTracker()

        DeadLetterConsumer._decode_and_track(message, tracker)

        assert tracker.origin_queue(9) == ""

    @pytest.fixture
    def decode_raises(self, mocker):
        """The decode raises something no body can make it raise."""
        return mocker.patch.object(
            dead_letter_consumer,
            "decode_dead_lettered_message",
            side_effect=LookupError("an internal bug"),
        )

    def test_a_decode_that_raises_propagates(
        self, decode_raises, make_dead_lettered_message
    ):
        message = make_dead_lettered_message(delivery_tag=9)

        with pytest.raises(LookupError, match="an internal bug"):
            DeadLetterConsumer._decode_and_track(message, AckTracker())

    def test_a_decode_that_raises_leaves_the_delivery_tracked(
        self, decode_raises, make_dead_lettered_message
    ):
        # Tracked before the decode, so the cleanup still owns it.
        message = make_dead_lettered_message(delivery_tag=9)
        tracker = AckTracker()

        with pytest.raises(LookupError):
            DeadLetterConsumer._decode_and_track(message, tracker)

        assert tracker.get(9) is message

    def test_a_decode_that_raises_records_no_origin_queue(
        self, decode_raises, make_dead_lettered_message
    ):
        # Nothing was decoded, so nothing may be recorded: a REPLAY naming the
        # tag is then skipped as unknown rather than sent anywhere.
        message = make_dead_lettered_message(delivery_tag=9)
        tracker = AckTracker()

        with pytest.raises(LookupError):
            DeadLetterConsumer._decode_and_track(message, tracker)

        assert tracker.origin_queue(9) is None


@pytest.mark.asyncio
class TestGetDeadLetterQueue:
    """``_get_dead_letter_queue`` passively asserts the global DLQ exists."""

    async def test_declares_queue_passively_by_configured_name(self, mocker):
        channel = mocker.MagicMock()
        channel.declare_queue = mocker.AsyncMock()

        await DeadLetterConsumer._get_dead_letter_queue(channel)

        channel.declare_queue.assert_awaited_once_with(
            _settings_module.settings.dead_letter_queue_name,
            passive=True,
            robust=False,
        )

    async def test_returns_the_declared_queue(self, mocker):
        channel = mocker.MagicMock()
        queue = mocker.MagicMock()
        channel.declare_queue = mocker.AsyncMock(return_value=queue)

        result = await DeadLetterConsumer._get_dead_letter_queue(channel)

        assert result is queue

    async def test_channel_closed_raises_queue_not_found(self, mocker):
        channel = mocker.MagicMock()
        channel.declare_queue = mocker.AsyncMock(
            side_effect=aio_pika.exceptions.ChannelClosed(404, "NOT_FOUND")
        )

        with pytest.raises(QueueNotFoundError):
            await DeadLetterConsumer._get_dead_letter_queue(channel)


@pytest.fixture
def mock_browse_channel(mocker, dlq_queue):
    """
    Mock the connector boundary ``browse`` uses for channel checkout.

    Wires ``get_channel_direct`` -> a channel mock, a no-op ``return_channel``,
    and points ``_get_dead_letter_queue`` at the DLQ queue so ``browse`` does
    not touch the real broker.

    ``get_channel_direct`` is patched with ``autospec=True`` (not a bare
    ``AsyncMock``) so the pool-selection kwarg is checked against the real
    connector signature: a misspelled ``durable_pool`` fails here instead of
    being silently swallowed.
    """
    channel = mocker.MagicMock()
    channel.set_qos = mocker.AsyncMock()
    mocker.patch.object(
        DeadLetterConsumer.connector,
        "get_channel_direct",
        autospec=True,
        return_value=channel,
    )
    mocker.patch.object(DeadLetterConsumer.connector, "return_channel")
    mocker.patch.object(
        DeadLetterConsumer,
        "_get_dead_letter_queue",
        new_callable=AsyncMock,
        return_value=dlq_queue,
    )
    return channel


@pytest.fixture
def mock_browse_with_client_acks(mocker):
    """Replace the inner browse generator so ``browse`` setup can be tested."""

    async def mock_gen(_queue, _ack_tracker, on_cleanup_complete=None):
        try:
            for _ in range(3):
                yield object()
        finally:
            if on_cleanup_complete:
                await on_cleanup_complete()

    mocker.patch.object(
        DeadLetterConsumer,
        "_browse_with_client_acks",
        side_effect=mock_gen,
    )


@pytest.mark.asyncio
class TestBrowseSetup:
    """``browse`` checks out a channel, sets prefetch, and finds the DLQ."""

    @pytest_asyncio.fixture(autouse=True)
    async def connect(self):
        await DeadLetterConsumer.connector.connect()

    async def test_returns_generator_tracker_and_channel(
        self, mock_browse_channel, mock_browse_with_client_acks
    ):
        generator, ack_tracker, channel = await DeadLetterConsumer.browse()

        assert isinstance(ack_tracker, AckTracker)
        assert channel is mock_browse_channel

        await generator.aclose()

    async def test_acquires_browse_channel_from_durable_pool(
        self, mock_browse_channel, mock_browse_with_client_acks
    ):
        generator, _, _ = await DeadLetterConsumer.browse()
        await generator.aclose()

        DeadLetterConsumer.connector.get_channel_direct.assert_awaited_once_with(
            durable_pool=True
        )

    async def test_full_browse_lifecycle_takes_exactly_one_checkout(
        self, mock_browse_channel, mock_browse_with_client_acks
    ):
        """
        REPLAY republishes on the browse channel, so the whole browse lifecycle
        must hold exactly ONE durable-pool checkout and release it once.
        """
        generator, _, _ = await DeadLetterConsumer.browse()
        async for _ in generator:
            pass
        await generator.aclose()

        assert DeadLetterConsumer.connector.get_channel_direct.await_count == 1
        return_channel = DeadLetterConsumer.connector.return_channel
        assert releases_of(return_channel, mock_browse_channel) == 1

    async def test_sets_configured_prefetch_count(
        self, mock_browse_channel, mock_browse_with_client_acks, mocker
    ):
        mocker.patch.object(
            _settings_module.settings, "dead_letter_browse_prefetch_count", 3
        )

        generator, _, _ = await DeadLetterConsumer.browse()
        await generator.aclose()

        mock_browse_channel.set_qos.assert_awaited_once_with(prefetch_count=3)

    async def test_returns_channel_to_pool_on_cleanup(
        self, mock_browse_channel, mock_browse_with_client_acks
    ):
        generator, _, _ = await DeadLetterConsumer.browse()
        await anext(generator)
        await generator.aclose()

        return_channel = DeadLetterConsumer.connector.return_channel
        assert releases_of(return_channel, mock_browse_channel) == 1

    async def test_releases_channel_when_set_qos_raises(self, mock_browse_channel):
        mock_browse_channel.set_qos.side_effect = RuntimeError("qos boom")

        with pytest.raises(RuntimeError, match="qos boom"):
            await DeadLetterConsumer.browse()

        return_channel = DeadLetterConsumer.connector.return_channel
        assert releases_of(return_channel, mock_browse_channel) == 1

    async def test_releases_channel_when_get_queue_raises(
        self, mock_browse_channel, mocker
    ):
        mocker.patch.object(
            DeadLetterConsumer,
            "_get_dead_letter_queue",
            new_callable=AsyncMock,
            side_effect=QueueNotFoundError(queue_name="events.dlq"),
        )

        with pytest.raises(QueueNotFoundError):
            await DeadLetterConsumer.browse()

        return_channel = DeadLetterConsumer.connector.return_channel
        assert releases_of(return_channel, mock_browse_channel) == 1

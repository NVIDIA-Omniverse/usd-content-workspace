# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio

import pytest
from notification_common.auth import principal_id
from notification_common.errors.errors import AuthenticationError, BadRequestError

from app.lib.permissions.storage_permissions import storage_permissions
from app.lib.rabbitmq import NonDurableQueueConsumer
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase, rabbitmq_connector
from tests.app.lib.rabbitmq.non_durable_queue_consumer.rigs import (
    CHANGED_RESOURCE_ID,
    PREVIOUS_RESOURCE_ID,
)
from tests.fixtures.mock_filter_group import filter_group
from tests.fixtures.pool_release import releases_of


@pytest.mark.asyncio
class TestGetInstance:
    async def test_raises_error_with_no_groups_or_queue_id(self, consumer):
        with pytest.raises(
            BadRequestError,
            match="Must provide either filter_groups " "or queue_id",
        ):
            await NonDurableQueueConsumer.get_instance()

    class TestWithQueueId:
        @pytest.fixture(autouse=True)
        def mocked_get_queue(self, consumer, mock_queue, mock_chan, mocker):
            return mocker.patch.object(
                RabbitMQBase,
                "get_queue",
                return_value=mock_queue,
            )

        @pytest.mark.parametrize(
            "new_filters, prev_filters, message",
            [
                (
                    None,
                    "p",
                    "Must provide new filter_groups " "when updating filters",
                ),
                (
                    "n",
                    None,
                    "Must provide previous_filter_groups " "when updating filters",
                ),
            ],
        )
        async def test_raises_error_with_missing_filters(
            self,
            new_filters,
            prev_filters,
            message,
            mock_pool_channel,
            mocker,
        ):
            spy = mocker.patch.object(NonDurableQueueConsumer, "update_queue")

            with pytest.raises(BadRequestError, match=message):
                # noinspection PyTypeChecker
                await NonDurableQueueConsumer.get_instance(
                    "test-queue-id",
                    new_filters,
                    prev_filters,
                )

            spy.assert_not_called()

        async def test_it_looks_up_queue(self, mocked_get_queue, mock_pool_channel):
            await NonDurableQueueConsumer.get_instance(queue_id="test-queue-id")
            mocked_get_queue.assert_called_once_with(mock_pool_channel, "test-queue-id")

        async def test_it_doesnt_update_the_queue(self, mock_pool_channel, mocker):
            spy = mocker.spy(NonDurableQueueConsumer, "update_queue")
            await NonDurableQueueConsumer.get_instance("test-queue-id")
            spy.assert_not_called()

        async def test_initializes_storage_permissions(
            self, mock_queue, mock_pool_channel, expected_scope, mocker
        ):
            mocked_init = mocker.patch.object(
                storage_permissions,
                "initialize",
                return_value=mock_queue,
            )
            await NonDurableQueueConsumer.get_instance("test-queue-id")
            mocked_init.assert_called_once_with(expected_scope, [])

        async def test_returns_instance_with_queue_and_id(
            self, mock_queue, mock_pool_channel
        ):
            instance = await NonDurableQueueConsumer.get_instance("test-queue-id-arg")
            assert isinstance(instance, NonDurableQueueConsumer)
            assert instance.queue_id == "test-queue-id-arg"
            assert instance.queue == mock_queue
            assert instance.channel == mock_pool_channel

    class TestWithFilterGroupsAndNoQueueId:
        @pytest.fixture(autouse=True)
        def mocked_create_queue(self, mock_queue, mocker):
            return mocker.patch.object(
                RabbitMQBase,
                "_create_queue",
                return_value=(
                    "test-queue-id",
                    mock_queue,
                ),
            )

        async def test_it_creates_a_queue(
            self,
            mocked_create_queue,
            filter_groups,
            mocker,
        ):
            mock_channel = mocker.MagicMock()
            mocker.patch.object(
                rabbitmq_connector,
                "get_channel_direct",
                return_value=mock_channel,
            )

            await NonDurableQueueConsumer.get_instance(filter_groups=filter_groups)
            mocked_create_queue.assert_called_once_with(
                mock_channel, filter_groups, False
            )

        async def test_initializes_storage_permissions(
            self,
            consumer,
            mock_queue,
            filter_groups,
            mock_pool_channel,
            expected_scope,
            mocker,
        ):
            mocked_init = mocker.patch.object(
                storage_permissions,
                "initialize",
                return_value=mock_queue,
            )
            await NonDurableQueueConsumer.get_instance(filter_groups=filter_groups)
            mocked_init.assert_called_once_with(expected_scope, filter_groups)

        async def test_doesnt_update_queue_when_no_prev(
            self,
            filter_groups,
            mock_pool_channel,
            mocker,
        ):
            spy = mocker.patch.object(NonDurableQueueConsumer, "update_queue")
            # noinspection PyTypeChecker
            await NonDurableQueueConsumer.get_instance(None, ["new"])
            spy.assert_not_called()

        async def test_raises_error_updating_without_initial(
            self,
            filter_groups,
            mock_pool_channel,
            mocker,
        ):
            spy = mocker.patch.object(NonDurableQueueConsumer, "update_queue")

            with pytest.raises(
                BadRequestError,
                match="Filters cannot be updated before "
                "consuming with initial filters",
            ):
                # noinspection PyTypeChecker
                await NonDurableQueueConsumer.get_instance(None, ["new"], ["old"])

            spy.assert_not_called()

        async def test_returns_instance_with_queue_and_id(
            self,
            mock_queue,
            filter_groups,
            mock_pool_channel,
        ):
            instance = await NonDurableQueueConsumer.get_instance(
                filter_groups=filter_groups
            )
            assert isinstance(instance, NonDurableQueueConsumer)
            assert instance.queue_id == "test-queue-id"
            assert instance.queue == mock_queue
            assert instance.channel == mock_pool_channel

        async def test_releases_channel_on_exception(
            self,
            mock_pool_channel,
            filter_groups,
            mocker,
        ):
            mocker.patch.object(
                RabbitMQBase,
                "_create_queue",
                side_effect=Exception("boom"),
            )
            mock_release = mocker.patch.object(
                rabbitmq_connector,
                "return_channel",
            )

            with pytest.raises(Exception, match="boom"):
                await NonDurableQueueConsumer.get_instance(filter_groups=filter_groups)

            assert releases_of(mock_release, mock_pool_channel) == 1

        async def test_releases_channel_on_cancellation(
            self,
            mock_pool_channel,
            filter_groups,
            mocker,
        ):
            # CancelledError is BaseException, not Exception. A bare
            # `except Exception:` would let the cancellation propagate
            # without returning the pool checkout, which is the leak
            # observed on the dev cluster (pool channels stuck at
            # client_count=1, broker consumer_count=0). Verify the
            # channel is returned to the pool on the cancellation path
            # too.
            mocker.patch.object(
                RabbitMQBase,
                "_create_queue",
                side_effect=asyncio.CancelledError(),
            )
            mock_release = mocker.patch.object(
                rabbitmq_connector,
                "return_channel",
            )

            with pytest.raises(asyncio.CancelledError):
                await NonDurableQueueConsumer.get_instance(filter_groups=filter_groups)

            assert releases_of(mock_release, mock_pool_channel) == 1


@pytest.mark.asyncio
class TestOneStreamOneCheckout:
    """
    Post-CCM counting contract (consumed by the capacity-surface Task):
    with the ConnectionChannelManager retired, one stream equals one
    direct pool checkout with no multiplexing layer in between. A
    successful ``get_instance`` takes exactly one checkout from the
    NON-DURABLE pool, and one ``cleanup_channel`` returns exactly one.

    The non-durable pin matters because the connector selects the pool
    from the ``durable_pool`` keyword: a stray ``durable_pool=True`` here
    would silently draw non-durable streams out of the durable pool, and
    no other test would catch it (durable consumers pass
    ``durable_pool=True`` on their own side).
    """

    @pytest.fixture(autouse=True)
    def mocked_get_queue(self, mock_queue, mocker):
        return mocker.patch.object(RabbitMQBase, "get_queue", return_value=mock_queue)

    async def test_get_instance_takes_exactly_one_pool_checkout(
        self, mock_queue, mock_pool_channel
    ):
        await NonDurableQueueConsumer.get_instance("test-queue-id")

        rabbitmq_connector.get_channel_direct.assert_called_once()

    async def test_get_instance_acquires_from_the_non_durable_pool(
        self, mock_queue, mock_pool_channel
    ):
        await NonDurableQueueConsumer.get_instance("test-queue-id")

        call = rabbitmq_connector.get_channel_direct.call_args
        assert call.kwargs.get("durable_pool") is not True
        assert True not in call.args

    async def test_cleanup_channel_returns_exactly_one_checkout(
        self, consumer, mock_chan, mock_return_channel
    ):
        await consumer.cleanup_channel()

        assert releases_of(mock_return_channel, mock_chan) == 1


@pytest.mark.asyncio
class TestGetInstanceResolvesThePrincipalFirst:
    """
    The principal is resolved before the pool checkout.

    That resolution can still raise -- a cache entry whose stored lifetime
    has lapsed reports as an authentication failure -- and the checkout at
    the top of ``get_instance`` sits outside the ``try`` that releases the
    channel, so a 401 raised between the checkout and the ``try`` would
    strand one non-durable pool channel per refused attach, and a 401
    raised after ``_create_queue`` would leave behind a queue nobody was
    told about. Resolving first is what makes a refused attach cost no
    channel and leave no queue.
    """

    @pytest.fixture
    def lapsed_token(self, mocker, authentication_enabled):
        authentication_enabled(True)
        mocker.patch.object(
            principal_id,
            "principal_id",
            side_effect=AuthenticationError("token expired"),
        )

    async def test_a_lapsed_token_fails_the_attach(
        self, filter_groups, lapsed_token, mock_pool_channel
    ):
        with pytest.raises(AuthenticationError):
            await NonDurableQueueConsumer.get_instance(filter_groups=filter_groups)

    async def test_a_lapsed_token_takes_no_pool_checkout(
        self, filter_groups, lapsed_token, mock_pool_channel
    ):
        with pytest.raises(AuthenticationError):
            await NonDurableQueueConsumer.get_instance(filter_groups=filter_groups)

        rabbitmq_connector.get_channel_direct.assert_not_called()


@pytest.mark.asyncio
class TestGetInstanceRecordsTheConnectTimeUpdateVerdict:
    """
    Issue b.yvu: ``get_instance`` records what ``update_queue`` said about
    the update the stream arrived with, on ``connect_time_update_changed``.

    That update is applied before the gRPC stream yields anything, so it
    never passes through the servicer's mid-stream loop and gets no
    acknowledgement from there. The servicer reads this attribute instead,
    to acknowledge it on the stream's first response -- so the recorded
    verdict is what a client reconnecting with a token AND an update is
    told about that update.

    It is recorded rather than recomputed on purpose: the "filters are
    unchanged, do nothing" predicate lives in ``update_queue`` and only
    there, and a servicer deriving the equality a second time could
    disagree with the branch that actually ran. These drive the REAL
    ``update_queue`` for the same reason -- only the broker rebind is
    stubbed -- so the recorded value is the verdict production would
    produce, not a stub's idea of it.

    ``None`` is its own state, distinct from ``False``: it means the
    request named no filter set at all -- a reattach carrying a token and
    nothing else -- so there is nothing the servicer could echo back.
    ``True`` covers both connects that DID take the request's set as one to
    establish: the fresh connect, which creates the queue with a binding per
    key derived from that set, and the connect-time update that rebound.
    """

    @pytest.fixture(autouse=True)
    def get_queue_returns_mock(self, mock_queue, mocker):
        mocker.patch.object(RabbitMQBase, "get_queue", return_value=mock_queue)

    @pytest.fixture(autouse=True)
    def no_broker_rebind(self, mocker):
        """
        Stub the only part of the real ``update_queue`` that needs a
        broker, so its verdict is reached the way production reaches it.
        """
        return mocker.patch.object(RabbitMQBase, "_update_bindings")

    @pytest.fixture
    def previous_filter_groups(self):
        return [filter_group(resource_id=PREVIOUS_RESOURCE_ID)]

    @pytest.fixture
    def changed_filter_groups(self):
        return [filter_group(resource_id=CHANGED_RESOURCE_ID)]

    @pytest.fixture
    def unchanged_filter_groups(self):
        # A separate list object carrying equal content — what a client
        # that re-sends its current filters on reconnect actually produces.
        return [filter_group(resource_id=PREVIOUS_RESOURCE_ID)]

    async def test_a_fresh_connect_records_that_it_established_the_requests_set(
        self, redis_disabled, mock_pool_channel, mock_queue, mocker
    ):
        # A fresh connect creates the queue with a binding per key derived
        # from the set the request named, so the set WAS established and the
        # client is entitled to an acknowledgement of it. Recorded as True,
        # the same verdict a connect-time update that rebound reports: the
        # servicer gates its opening acknowledgement on the value not being
        # None, and a fresh connect recording None would leave every new
        # queue's opening set unacknowledged.
        mocker.patch.object(
            RabbitMQBase, "_create_queue", return_value=("test-queue-id", mock_queue)
        )

        consumer = await NonDurableQueueConsumer.get_instance(
            filter_groups=[filter_group(resource_id=PREVIOUS_RESOURCE_ID)]
        )

        assert consumer.connect_time_update_changed is True

    async def test_a_plain_reconnect_records_no_verdict(
        self, redis_disabled, mock_pool_channel
    ):
        # A token-only reattach asks for no update, so there is nothing to
        # report -- and the servicer sends no acknowledgement for it.
        consumer = await NonDurableQueueConsumer.get_instance(queue_id="test-queue-id")

        assert consumer.connect_time_update_changed is None

    async def test_an_update_that_rebound_the_queue_records_true(
        self,
        redis_disabled,
        mock_pool_channel,
        previous_filter_groups,
        changed_filter_groups,
    ):
        consumer = await NonDurableQueueConsumer.get_instance(
            queue_id="test-queue-id",
            filter_groups=changed_filter_groups,
            previous_filter_groups=previous_filter_groups,
        )

        assert consumer.connect_time_update_changed is True

    async def test_an_update_that_changed_nothing_records_false(
        self,
        redis_disabled,
        mock_pool_channel,
        previous_filter_groups,
        unchanged_filter_groups,
    ):
        # The documented reconnect where a client re-sends the filters it
        # already has. It is False, not None: the request DID name two
        # sets, and the client is entitled to be told they matched.
        consumer = await NonDurableQueueConsumer.get_instance(
            queue_id="test-queue-id",
            filter_groups=unchanged_filter_groups,
            previous_filter_groups=previous_filter_groups,
        )

        assert consumer.connect_time_update_changed is False

    async def test_a_consumer_built_outside_get_instance_records_no_verdict(
        self, mock_queue, mock_chan
    ):
        # The attribute has to exist before ``get_instance`` reaches its
        # update, because the servicer reads it on every stream -- including
        # the ones that never had a connect-time update to record.
        consumer = NonDurableQueueConsumer(mock_queue, "test-queue-id", mock_chan)

        assert consumer.connect_time_update_changed is None

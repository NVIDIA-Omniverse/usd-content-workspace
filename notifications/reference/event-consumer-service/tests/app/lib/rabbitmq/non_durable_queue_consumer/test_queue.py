# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
import uuid

import pytest
from notification_common.auth import principal_id
from notification_common.errors.errors import BadRequestError, ServerError

from app.lib.permissions.storage_permissions import storage_permissions
from app.lib.rabbitmq import NonDurableQueueConsumer
from app.lib.queue_names import redact_queue_name, redact_reconnect_token
from app.lib.rabbitmq import rabbitmq_base as ndq_base_module
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.fixtures.mock_filter_group import filter_group
from tests.fixtures.queue_id_bounds import MAX_QUEUE_ID_LENGTH
from tests.fixtures.reconnect_token import RECONNECT_TOKEN as SECRET_TOKEN


class _ChannelAssignmentWitness(NonDurableQueueConsumer):
    """
    A consumer that records what ``__init__`` had already bound at the
    moment it assigned ``self.channel``.

    The finished object cannot tell the assignment order apart -- every
    attribute is present once ``__init__`` returns -- so the ``channel``
    setter is where the order is observable.
    """

    def __init__(self, *args, **kwargs):
        self.bound_at_channel_assignment = {}
        super().__init__(*args, **kwargs)

    @property
    def channel(self):
        return self._channel

    @channel.setter
    def channel(self, value):
        if not self.bound_at_channel_assignment:
            self.bound_at_channel_assignment = {
                "queue_id": hasattr(self, "queue_id"),
                "_cache_scope": hasattr(self, "_cache_scope"),
            }
        self._channel = value


class TestInitAssignmentOrder:
    """
    ``__del__``'s ``hasattr(self, "channel")`` guard is read as "``__init__``
    got at least as far as ``queue_id``" -- by the handler's own comment and
    by four doc surfaces that repeat it. That reading holds only while
    ``queue_id`` is assigned BEFORE ``channel``, and ``_cache_scope`` after
    it (see the ``__init__`` comment the consumer carries). Reordering those
    lines is a silent way to break every one of those claims, so the order
    is pinned here.
    """

    @pytest.fixture
    def bound_at_channel_assignment(self, mock_queue, mock_chan):
        witness = _ChannelAssignmentWitness(mock_queue, "test-queue-id", mock_chan)
        return witness.bound_at_channel_assignment

    def test_queue_id_is_bound_before_the_channel(self, bound_at_channel_assignment):
        assert bound_at_channel_assignment["queue_id"] is True

    def test_the_cache_scope_is_bound_after_the_channel(
        self, bound_at_channel_assignment
    ):
        assert bound_at_channel_assignment["_cache_scope"] is False


@pytest.mark.asyncio
class TestQueueName:
    @pytest.fixture
    def test_nd_queue_name(self):
        return "event-queue:test-id:nd"

    @pytest.fixture
    def mock_base_queue_name(self):
        return "event-queue:some-uuid-here"

    @pytest.fixture
    def mock_base_queue_name_method(self, mocker, mock_base_queue_name):
        return mocker.patch.object(
            RabbitMQBase,
            "_queue_name",
            return_value=mock_base_queue_name,
        )

    @pytest.fixture
    def mock_nd_queue_name_method(self, mocker, test_nd_queue_name):
        return mocker.patch.object(
            NonDurableQueueConsumer,
            "_queue_name",
            return_value=test_nd_queue_name,
        )

    @pytest.fixture
    def mock_create_queue_setup(self, mocker, mock_pool_channel, mock_queue):
        mock_exchange = mocker.AsyncMock()

        mock_pool_channel.declare_queue = mocker.AsyncMock(return_value=mock_queue)
        mocker.patch.object(
            NonDurableQueueConsumer.connector,
            "get_exchange",
            return_value=mock_exchange,
        )

        mock_uuid = mocker.patch.object(uuid, "uuid4")
        mock_uuid.return_value = "test-uuid"

        mocker.patch.object(
            ndq_base_module,
            "binding_keys_from_filters",
            return_value=["key1", "key2"],
        )

        return mock_queue

    async def test_queue_name_appends_nd_suffix(
        self,
        mock_base_queue_name_method,
        mock_base_queue_name,
    ):
        result = await NonDurableQueueConsumer._queue_name("some-uuid-here")
        assert result == f"{mock_base_queue_name}:nd"

    async def test_unmocked_name_is_the_prefixed_queue_id_with_the_nd_suffix(self):
        """
        The whole non-durable broker name, composed through the real base
        method rather than a patched one.

        The two tests above stub ``RabbitMQBase._queue_name``, so they pin
        only the suffix and would keep passing if the base composition
        changed underneath them. This is the end-to-end shape: the name
        derives from the queue id alone, with no principal component.
        """
        result = await NonDurableQueueConsumer._queue_name("some-uuid-here")

        assert result == "event-queue:some-uuid-here:nd"

    async def test_unmocked_name_does_not_resolve_a_principal_id(self, mocker):
        """
        Naming a non-durable queue never touches the caller's identity.

        ``principal_id`` is patched where it lives -- the naming path no
        longer imports it, so there is nothing to patch on the consumer
        module.
        """
        resolve = mocker.patch.object(principal_id, "principal_id")

        await NonDurableQueueConsumer._queue_name("some-uuid-here")

        resolve.assert_not_called()

    async def test_max_length_name_stays_under_the_rabbitmq_byte_limit(self):
        """
        The ``:nd`` suffix makes this the longest broker name the shared
        length bound has to cover, so it is the spelling that decides
        whether a maximum-length id is safe: ``event-queue:`` (12) plus 200
        plus ``:nd`` (3) is 215 bytes, inside RabbitMQ's 255-byte limit.
        The durable spelling is guarded in ``rabbitmq_base/test_get_queue.py``.
        """
        max_queue_id = "a" * MAX_QUEUE_ID_LENGTH

        name = await NonDurableQueueConsumer._queue_name(max_queue_id)

        assert len(name.encode("utf-8")) < 255

    async def test_queue_name_calls_base_class_method(
        self, mock_base_queue_name_method
    ):
        mock_queue_id = "test-uuid"
        await NonDurableQueueConsumer._queue_name(mock_queue_id)
        mock_base_queue_name_method.assert_called_once_with(mock_queue_id)

    async def test_get_queue_uses_overridden_queue_name(
        self,
        mocker,
        mock_pool_channel,
        mock_nd_queue_name_method,
        test_nd_queue_name,
        mock_queue,
    ):
        mock_pool_channel.declare_queue = mocker.AsyncMock(
            return_value=mock_queue,
        )

        result = await NonDurableQueueConsumer.get_queue(mock_pool_channel, "test-id")

        mock_pool_channel.declare_queue.assert_called_once_with(
            test_nd_queue_name,
            passive=True,
            robust=False,
        )
        assert result == mock_queue

    async def test_create_queue_uses_overridden_name(
        self,
        mock_pool_channel,
        filter_groups,
        mock_nd_queue_name_method,
        mock_create_queue_setup,
        test_nd_queue_name,
    ):
        queue_id, queue = await NonDurableQueueConsumer._create_queue(
            mock_pool_channel, filter_groups, False
        )

        mock_pool_channel.declare_queue.assert_called_once_with(
            test_nd_queue_name,
            arguments={"x-queue-type": "classic", "x-expires": 20000},
            durable=True,
            robust=False,
        )
        assert queue_id == "test-uuid"
        assert queue == mock_create_queue_setup


class TestQueueRef:
    """
    ``queue_ref`` is the stand-in every observability site uses in place of
    ``queue_id``, which on a non-durable consumer IS the reconnect token.
    """

    def test_is_the_redacted_form_of_the_queue_id(self, mock_queue, mock_chan):
        consumer = NonDurableQueueConsumer(mock_queue, SECRET_TOKEN, mock_chan)

        assert consumer.queue_ref == redact_reconnect_token(SECRET_TOKEN)

    def test_does_not_contain_the_queue_id(self, mock_queue, mock_chan):
        consumer = NonDurableQueueConsumer(mock_queue, SECRET_TOKEN, mock_chan)

        assert SECRET_TOKEN not in consumer.queue_ref

    def test_is_stable_across_instances_for_the_same_queue_id(
        self, mock_queue, mock_chan
    ):
        # Correlation across pods and restarts is the point: two consumers
        # for one stream must report the same reference.
        first = NonDurableQueueConsumer(mock_queue, SECRET_TOKEN, mock_chan)
        second = NonDurableQueueConsumer(mock_queue, SECRET_TOKEN, mock_chan)

        assert first.queue_ref == second.queue_ref

    def test_differs_for_a_different_queue_id(self, mock_queue, mock_chan):
        first = NonDurableQueueConsumer(mock_queue, SECRET_TOKEN, mock_chan)
        second = NonDurableQueueConsumer(mock_queue, f"{SECRET_TOKEN}-2", mock_chan)

        assert first.queue_ref != second.queue_ref


@pytest.mark.asyncio
class TestCreateQueueLogHygiene:
    """
    The DEBUG lines a non-durable create writes see the reconnect token
    before the client does.

    This is where the token first exists, and the create logs both the id
    and the broker name derived from it -- so both have to be redacted, and
    the redaction has to survive going through this subclass's
    ``_queue_name`` override, which is what makes the name recognisable as
    non-durable in the first place.
    """

    @pytest.fixture
    def create_records(
        self, caplog, mocker, mock_pool_channel, mock_queue, filter_groups
    ):
        async def _run():
            mock_pool_channel.declare_queue = mocker.AsyncMock(return_value=mock_queue)
            mocker.patch.object(
                NonDurableQueueConsumer.connector, "get_exchange", return_value="ex"
            )

            with caplog.at_level(logging.DEBUG, logger=ndq_base_module.logger.name):
                await NonDurableQueueConsumer._create_queue(
                    mock_pool_channel, filter_groups, False, queue_id=SECRET_TOKEN
                )
            return caplog.records

        return _run

    async def test_a_create_logs_something_to_inspect(self, create_records):
        # Guards the guards below: an empty capture would make them vacuous.
        assert await create_records() != []

    async def test_no_record_names_the_reconnect_token(self, create_records):
        records = await create_records()

        assert [r for r in records if SECRET_TOKEN in r.getMessage()] == []

    async def test_the_id_is_logged_as_the_redacted_reference(self, create_records):
        records = await create_records()
        expected = redact_reconnect_token(SECRET_TOKEN)

        assert any(expected in record.getMessage() for record in records)

    async def test_the_broker_name_is_logged_in_redacted_form(self, create_records):
        # The name keeps its shape -- prefix and `:nd` suffix -- so an
        # operator still reads it as the queue name it is.
        records = await create_records()
        expected = redact_queue_name(f"event-queue:{SECRET_TOKEN}:nd")

        assert any(expected in record.getMessage() for record in records)


@pytest.mark.asyncio
class TestGetQueueDoesNotValidateTheQueueId:
    """
    The non-durable lookup id is a reconnect token, not a durable queue id.

    ``DurableQueueConsumer`` overrides ``get_queue`` to enforce
    ``QUEUE_ID_PATTERN``; the non-durable path deliberately inherits the
    unvalidated base method, so an unrecognised token reaches the broker and
    fails as "queue not found" rather than being rejected as malformed.
    """

    async def test_a_token_outside_the_durable_pattern_reaches_the_broker(
        self, mocker, mock_pool_channel, mock_queue
    ):
        mock_pool_channel.declare_queue = mocker.AsyncMock(return_value=mock_queue)

        await NonDurableQueueConsumer.get_queue(mock_pool_channel, "a" * 201)

        mock_pool_channel.declare_queue.assert_called_once_with(
            f"event-queue:{'a' * 201}:nd",
            passive=True,
            robust=False,
        )


@pytest.mark.asyncio
class TestUpdateQueue:
    @pytest.fixture
    def scoped_consumer(self, consumer, expected_scope):
        """
        The module ``consumer`` fixture builds the consumer directly, so it
        carries no cache scope; ``get_instance`` is what binds one in
        production. Tests that reach the mutation path past the scope guard
        need the scope the real construction path would have set.
        """
        consumer._cache_scope = expected_scope
        return consumer

    async def test_does_nothing_if_filters_unchanged(
        self, consumer, filter_groups, mocker
    ):
        spy = mocker.spy(storage_permissions, "initialize")
        await consumer.update_queue(filter_groups, filter_groups)
        spy.assert_not_called()

    async def test_reports_the_cache_was_not_initialized_if_unchanged(
        self, consumer, filter_groups
    ):
        # The return value is the caller's signal: ``get_instance`` runs its
        # own ``storage_permissions.initialize`` only when this is False, so
        # an unchanged pair must not claim the cache was primed.
        assert await consumer.update_queue(filter_groups, filter_groups) is False

    @pytest.mark.parametrize(
        "new_filters, prev_filters",
        [(["new"], []), ([], ["prev"])],
    )
    async def test_raises_error_if_filters_missing(
        self, consumer, new_filters, prev_filters, mocker
    ):
        spy = mocker.spy(storage_permissions, "initialize")

        with pytest.raises(
            BadRequestError,
            match="Must provide new_filter_groups and "
            "previous_filter_groups when updating "
            "filters",
        ):
            await consumer.update_queue(new_filters, prev_filters)

        spy.assert_not_called()

    async def test_initializes_storage_cache_under_the_consumers_own_scope(
        self, scoped_consumer, expected_scope, mocker
    ):
        # The gRPC mid-stream filter update reaches this method from the
        # servicer, which holds no scope of its own -- so the cache has to
        # be re-initialized under the one the consumer derived at connect.
        mocker.patch.object(scoped_consumer, "_update_bindings")
        spy = mocker.patch.object(storage_permissions, "initialize")
        new_groups = [filter_group()]
        # noinspection PyTypeChecker
        await scoped_consumer.update_queue(new_groups, ["old_groups"])
        spy.assert_called_once_with(expected_scope, new_groups)

    async def test_raises_server_error_if_the_cache_scope_is_not_set(
        self, consumer, mocker
    ):
        # A consumer built outside ``get_instance`` carries no scope, and
        # initializing under whatever scope the ambient context happens to
        # hold would prime the cache for the wrong stream.
        spy = mocker.patch.object(storage_permissions, "initialize")

        with pytest.raises(ServerError, match="Cache scope is not set"):
            # noinspection PyTypeChecker
            await consumer.update_queue(["new"], ["old"])

        spy.assert_not_called()

    async def test_reports_the_cache_was_initialized_when_filters_changed(
        self, scoped_consumer, mocker
    ):
        mocker.patch.object(scoped_consumer, "_update_bindings")
        # noinspection PyTypeChecker
        assert await scoped_consumer.update_queue(["new"], ["old"]) is True

    async def test_updates_bindings_on_the_queue(self, scoped_consumer, mocker):
        spy = mocker.patch.object(scoped_consumer, "_update_bindings")
        # noinspection PyTypeChecker
        await scoped_consumer.update_queue(["b"], ["a"])

        spy.assert_called_once_with(
            scoped_consumer.channel,
            scoped_consumer.queue,
            ["a"],
            ["b"],
        )

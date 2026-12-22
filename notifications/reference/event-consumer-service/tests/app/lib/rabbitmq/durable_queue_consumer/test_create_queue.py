# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import uuid
from unittest.mock import call

import aio_pika
import pytest
import pytest_asyncio
from notification_common.auth import principal_id as principal_id_module
from notification_common.errors.errors import (
    AuthorizationError,
    AuthenticationError,
    UnprocessableError,
)

from app.config import settings as _settings_module

from app.lib.permissions import permissions
from app.lib.rabbitmq import DurableQueueConsumer, rabbitmq_base
from app.lib.rabbitmq import durable_queue_consumer as dqc_module
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.fixtures.queue_id_bounds import (
    MALFORMED_QUEUE_IDS,
    MALFORMED_QUEUE_ID_IDS,
    MAX_QUEUE_ID_LENGTH,
)
from tests.app.lib.rabbitmq.durable_queue_consumer.samples import (
    GATED_QUEUE_ID,
    drive_create,
)

#: The real permission check, captured at import time. The suite's autouse
#: ``before_each`` fixture replaces it for every test, and the per-queue
#: create case below needs the genuine one.
_REAL_CAN_OR_RAISE = permissions._can_or_raise


@pytest.mark.asyncio
class TestCreatQueue:
    @pytest_asyncio.fixture(autouse=True)
    async def connect(self, consumer):
        await consumer.connector.connect()

    async def test_raises_error_if_not_allowed_to_create_durable_queues(
        self, consumer, mocker
    ):
        mocker.patch.object(
            permissions,
            "raise_if_cant_create_durable_queue",
            side_effect=AuthorizationError("pe"),
        )

        with pytest.raises(AuthorizationError, match="pe"):
            await consumer.create_queue([])

    async def test_acquires_from_the_durable_pool(
        self, consumer, filter_groups, mock_channel_context, mocker
    ):
        mocker.patch.object(consumer.connector, "get_exchange")

        await consumer.create_queue(filter_groups)

        # noinspection PyUnresolvedReferences
        DurableQueueConsumer.connector.get_channel.assert_called_once_with(
            durable_pool=True
        )

    async def test_existence_probe_takes_no_pool_checkout(
        self,
        mock_chan,
        mock_temp_chan,
        filter_groups,
        consumer,
        mock_channel_context,
        mock_queue_id,
        mocker,
    ):
        # The passive existence probe runs on a temporary channel that
        # bypasses both pools by design. A refactor that moved it onto a
        # pool would double the durable pool's checkouts per create.
        mock_get_channel_direct = mocker.patch.object(
            consumer.connector, "get_channel_direct", autospec=True
        )

        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)

        mock_get_channel_direct.assert_not_called()

    async def test_declares_queue_with_id_in_name(
        self,
        mock_chan,
        consumer,
        mock_queue_name,
        filter_groups,
        mock_channel_context,
        mocker,
    ):
        mocker.patch.object(uuid, "uuid4", return_value="test-queue-id")
        # Mock get_exchange so the connector's dead-letter topology
        # declare does not land on mock_chan and break the single-call
        # assertion on the durable queue declaration below.
        mocker.patch.object(consumer.connector, "get_exchange")
        await consumer.create_queue(filter_groups)
        mock_chan.declare_queue.assert_called_once_with(
            mock_queue_name,
            durable=True,
            arguments={
                "x-queue-type": "quorum",
                "x-dead-letter-exchange": (
                    _settings_module.settings.dead_letter_exchange_name
                ),
                "x-dead-letter-routing-key": (
                    _settings_module.settings.dead_letter_routing_key
                ),
            },
            robust=False,
        )

    async def test_gets_exchange(
        self, mock_chan, filter_groups, consumer, mock_channel_context, mocker
    ):
        mock_get_exchange = mocker.patch.object(consumer.connector, "get_exchange")

        await consumer.create_queue(filter_groups)
        mock_get_exchange.assert_called_once_with(mock_chan)

    async def test_gets_binding_keys(
        self,
        mock_chan,
        mock_queue,
        consumer,
        filter_groups,
        mock_channel_context,
        mocker,
    ):
        spy = mocker.patch.object(rabbitmq_base, "binding_keys_from_filters")
        groups = filter_groups

        await consumer.create_queue(groups)
        spy.assert_called_once_with(groups)

    async def test_binds_queues(
        self,
        mock_chan,
        mock_queue,
        consumer,
        filter_groups,
        mock_channel_context,
        mocker,
    ):
        mocker.patch.object(
            rabbitmq_base, "binding_keys_from_filters", return_value=["e1", "e2"]
        )
        mock_chan.declare_queue.return_value = mock_queue
        mocker.patch.object(
            consumer.connector, "get_exchange", return_value="test-exchange"
        )
        await consumer.create_queue(filter_groups)

        mock_queue.bind.assert_has_calls(
            [call("test-exchange", "e1"), call("test-exchange", "e2")]
        )

    async def test_returns_queue_id(
        self, mock_chan, mocker, filter_groups, consumer, mock_channel_context
    ):
        mocker.patch.object(uuid, "uuid4", return_value="test-id")
        queue_id, _ = await consumer.create_queue(filter_groups)
        assert queue_id == "test-id"

    async def test_no_id_path_reports_created_true(
        self, mock_chan, mocker, filter_groups, consumer, mock_channel_context
    ):
        # Backwards-compat: with no supplied queue_id the server mints a
        # uuid4 and always declares a fresh queue, so created is True.
        mocker.patch.object(uuid, "uuid4", return_value="test-id")
        _, created = await consumer.create_queue(filter_groups)
        assert created is True

    async def test_no_id_path_does_not_run_existence_probe(
        self, mock_chan, mocker, filter_groups, consumer, mock_channel_context
    ):
        # The passive existence probe is only for the ensure-exists
        # (supplied-id) path; the no-id path never opens a temporary
        # channel.
        mocker.patch.object(uuid, "uuid4", return_value="test-id")
        await consumer.create_queue(filter_groups)
        # noinspection PyUnresolvedReferences
        DurableQueueConsumer.connector.get_temporary_channel.assert_not_called()

    async def test_supplied_new_id_returns_that_id(
        self,
        mock_chan,
        mock_temp_chan,
        mocker,
        filter_groups,
        consumer,
        mock_channel_context,
        mock_queue_id,
    ):
        # Probe misses (ChannelClosed) -> queue is created and the
        # supplied id is returned unchanged.
        mock_temp_chan.declare_queue.side_effect = aio_pika.exceptions.ChannelClosed(
            0, "not found"
        )
        mocker.patch.object(consumer.connector, "get_exchange")
        queue_id, _ = await consumer.create_queue(filter_groups, queue_id=mock_queue_id)
        assert queue_id == mock_queue_id

    async def test_supplied_new_id_reports_created_true(
        self,
        mock_chan,
        mock_temp_chan,
        mocker,
        filter_groups,
        consumer,
        mock_channel_context,
        mock_queue_id,
    ):
        mock_temp_chan.declare_queue.side_effect = aio_pika.exceptions.ChannelClosed(
            0, "not found"
        )
        mocker.patch.object(consumer.connector, "get_exchange")
        _, created = await consumer.create_queue(filter_groups, queue_id=mock_queue_id)
        assert created is True

    async def test_supplied_new_id_declares_queue_with_id_in_name(
        self,
        mock_chan,
        mock_temp_chan,
        mocker,
        filter_groups,
        consumer,
        mock_channel_context,
        mock_queue_id,
        mock_queue_name,
    ):
        mock_temp_chan.declare_queue.side_effect = aio_pika.exceptions.ChannelClosed(
            0, "not found"
        )
        mocker.patch.object(consumer.connector, "get_exchange")
        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)
        mock_chan.declare_queue.assert_called_once_with(
            mock_queue_name,
            durable=True,
            arguments={
                "x-queue-type": "quorum",
                "x-dead-letter-exchange": (
                    _settings_module.settings.dead_letter_exchange_name
                ),
                "x-dead-letter-routing-key": (
                    _settings_module.settings.dead_letter_routing_key
                ),
            },
            robust=False,
        )

    async def test_supplied_new_id_binds_queue(
        self,
        mock_chan,
        mock_temp_chan,
        mock_queue,
        mocker,
        filter_groups,
        consumer,
        mock_channel_context,
        mock_queue_id,
    ):
        mock_temp_chan.declare_queue.side_effect = aio_pika.exceptions.ChannelClosed(
            0, "not found"
        )
        mocker.patch.object(
            rabbitmq_base, "binding_keys_from_filters", return_value=["e1", "e2"]
        )
        mock_chan.declare_queue.return_value = mock_queue
        mocker.patch.object(
            consumer.connector, "get_exchange", return_value="test-exchange"
        )
        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)
        mock_queue.bind.assert_has_calls(
            [call("test-exchange", "e1"), call("test-exchange", "e2")]
        )

    async def test_supplied_new_id_does_not_use_assert_queue_exists(
        self,
        mock_chan,
        mock_temp_chan,
        mocker,
        filter_groups,
        consumer,
        mock_channel_context,
        mock_queue_id,
    ):
        # The probe is a single passive declare on a temporary channel,
        # NOT the retrying _assert_queue_exists helper. Using the helper
        # would incur a multi-second retry/sleep on every create-new
        # call (SR-4.2a).
        mock_temp_chan.declare_queue.side_effect = aio_pika.exceptions.ChannelClosed(
            0, "not found"
        )
        mocker.patch.object(consumer.connector, "get_exchange")
        spy = mocker.patch.object(RabbitMQBase, "_assert_queue_exists")
        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)
        spy.assert_not_called()

    async def test_existing_id_returns_that_id(
        self,
        mock_chan,
        mock_temp_chan,
        filter_groups,
        consumer,
        mock_channel_context,
        mock_queue_id,
    ):
        # Probe succeeds (passive declare returns) -> the queue already
        # exists and the supplied id is returned unchanged.
        queue_id, _ = await consumer.create_queue(filter_groups, queue_id=mock_queue_id)
        assert queue_id == mock_queue_id

    async def test_existing_id_reports_created_false(
        self,
        mock_chan,
        mock_temp_chan,
        filter_groups,
        consumer,
        mock_channel_context,
        mock_queue_id,
    ):
        _, created = await consumer.create_queue(filter_groups, queue_id=mock_queue_id)
        assert created is False

    async def test_existing_id_does_not_declare_on_pool_channel(
        self,
        mock_chan,
        mock_temp_chan,
        filter_groups,
        consumer,
        mock_channel_context,
        mock_queue_id,
    ):
        # The already-exists path must not re-declare the queue on the
        # pool channel (the probe succeeded).
        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)
        mock_chan.declare_queue.assert_not_called()

    async def test_existing_id_does_not_bind(
        self,
        mock_chan,
        mock_temp_chan,
        mock_queue,
        filter_groups,
        consumer,
        mock_channel_context,
        mock_queue_id,
    ):
        # Bindings are left untouched on the already-exists path.
        await consumer.create_queue(filter_groups, queue_id=mock_queue_id)
        mock_queue.bind.assert_not_called()

    async def test_existing_id_ignores_empty_filter_groups(
        self,
        mock_chan,
        mock_temp_chan,
        consumer,
        mock_channel_context,
        mock_queue_id,
    ):
        # On the already-exists path filter_groups are ignored: the
        # empty-filters guard (which would otherwise raise) is never
        # reached because the queue is returned before _create_queue.
        queue_id, created = await consumer.create_queue([], queue_id=mock_queue_id)
        assert (queue_id, created) == (mock_queue_id, False)

    async def test_supplied_new_id_still_requires_filter_groups(
        self,
        mock_chan,
        mock_temp_chan,
        mocker,
        consumer,
        mock_channel_context,
        mock_queue_id,
    ):
        # On the create path (probe misses) empty filter_groups still
        # trips the empty-filters guard.
        mock_temp_chan.declare_queue.side_effect = aio_pika.exceptions.ChannelClosed(
            0, "not found"
        )
        mocker.patch.object(consumer.connector, "get_exchange")
        with pytest.raises(UnprocessableError, match="without any filters"):
            await consumer.create_queue([], queue_id=mock_queue_id)


@pytest.mark.asyncio
class TestCreateQueueValidatesTheSuppliedId:
    """
    The ``QUEUE_ID_PATTERN`` bound is enforced by core create, not only by
    the surfaces in front of it.

    An id reaching here has already passed the gRPC or REST boundary check,
    so a rejection at this layer means one of those was bypassed. Keeping
    the check here too is what makes "no over-long id ever becomes a broker
    name" a property of the code rather than a claim about an enumerated
    list of call sites -- a new surface cannot quietly fall off it.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def connect(self, consumer):
        await consumer.connector.connect()

    @pytest.fixture
    def raise_if_cant_create(self, mocker):
        return mocker.patch.object(permissions, "raise_if_cant_create_durable_queue")

    @pytest.mark.parametrize(
        "invalid_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_rejects_a_malformed_supplied_id(
        self, invalid_id, filter_groups, consumer, mock_channel_context
    ):
        with pytest.raises(UnprocessableError, match="Invalid queue_id"):
            await consumer.create_queue(filter_groups, queue_id=invalid_id)

    @pytest.mark.parametrize(
        "invalid_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_rejects_before_the_permissions_round_trip(
        self,
        invalid_id,
        raise_if_cant_create,
        filter_groups,
        consumer,
        mock_channel_context,
    ):
        with pytest.raises(UnprocessableError):
            await consumer.create_queue(filter_groups, queue_id=invalid_id)

        raise_if_cant_create.assert_not_called()

    @pytest.mark.parametrize(
        "invalid_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_rejects_before_any_broker_work(
        self,
        invalid_id,
        filter_groups,
        consumer,
        mock_channel_context,
        mock_chan,
        mock_temp_chan,
    ):
        # Neither the existence probe's temporary channel nor the pool
        # channel's declare may be reached: an over-long id that got that
        # far would die building the AMQP frame instead, as a bare
        # ValueError naming neither the field nor the rule it broke.
        with pytest.raises(UnprocessableError):
            await consumer.create_queue(filter_groups, queue_id=invalid_id)

        mock_temp_chan.declare_queue.assert_not_called()
        mock_chan.declare_queue.assert_not_called()

    async def test_accepts_an_id_at_the_length_bound(
        self,
        mocker,
        filter_groups,
        consumer,
        mock_channel_context,
        mock_chan,
        mock_temp_chan,
    ):
        mock_temp_chan.declare_queue.side_effect = aio_pika.exceptions.ChannelClosed(
            0, "not found"
        )
        mocker.patch.object(consumer.connector, "get_exchange")

        queue_id, created = await consumer.create_queue(
            filter_groups, queue_id="a" * MAX_QUEUE_ID_LENGTH
        )

        assert (queue_id, created) == ("a" * MAX_QUEUE_ID_LENGTH, True)

    async def test_does_not_validate_the_server_minted_id(
        self, mocker, filter_groups, consumer, mock_channel_context
    ):
        # The no-id path mints a uuid4 itself, so there is nothing
        # client-supplied to reject; the check must not fire on it.
        mocker.patch.object(consumer.connector, "get_exchange")

        _, created = await consumer.create_queue(filter_groups)

        assert created is True


@pytest.mark.asyncio
class TestCreateQueueResolvesThePrincipalFirst:
    """
    The principal is resolved before anything with a side effect.

    That resolution can still raise -- a cache entry whose stored lifetime
    has lapsed reports as an authentication failure -- and a 401 raised
    after the declare-and-bind would fail a create that had already
    happened, leaving a queue nobody was told about.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def connect(self, consumer):
        await consumer.connector.connect()

    @pytest.fixture
    def lapsed_token(self, mocker, authentication_enabled):
        authentication_enabled(True)
        mocker.patch.object(
            principal_id_module,
            "principal_id",
            side_effect=AuthenticationError("token expired"),
        )

    async def test_a_lapsed_token_fails_the_create(
        self, consumer, filter_groups, lapsed_token, mock_channel_context
    ):
        with pytest.raises(AuthenticationError):
            await consumer.create_queue(filter_groups)

    async def test_a_lapsed_token_skips_the_permissions_round_trip(
        self, mocker, consumer, filter_groups, lapsed_token, mock_channel_context
    ):
        raise_if_cant_create = mocker.patch.object(
            permissions, "raise_if_cant_create_durable_queue"
        )

        with pytest.raises(AuthenticationError):
            await consumer.create_queue(filter_groups)

        raise_if_cant_create.assert_not_called()

    async def test_a_lapsed_token_does_no_broker_work(
        self,
        consumer,
        filter_groups,
        lapsed_token,
        mock_channel_context,
        mock_chan,
        mock_temp_chan,
    ):
        with pytest.raises(AuthenticationError):
            await consumer.create_queue(filter_groups)

        mock_temp_chan.declare_queue.assert_not_called()
        mock_chan.declare_queue.assert_not_called()

    async def test_the_resolved_principal_is_what_the_audit_line_is_given(
        self,
        mocker,
        consumer,
        filter_groups,
        mock_principal,
        mock_channel_context,
        mock_queue,
        mock_chan,
        authentication_enabled,
    ):
        # The line must report the principal resolved up front, not one
        # re-read after the work it describes.
        authentication_enabled(True)
        mocker.patch.object(consumer.connector, "get_exchange")
        mock_chan.declare_queue.return_value = mock_queue
        log_queue_created = mocker.patch.object(consumer, "_log_queue_created")

        await consumer.create_queue(filter_groups)

        assert log_queue_created.call_args.args[2] == mock_principal


#: The id a server-assigned create mints, with the consumer module's uuid
#: pinned.
_MINTED_QUEUE_ID = "minted-queue-id"


@pytest.mark.asyncio
class TestCreateQueueWithAServerAssignedId:
    """
    A create that names no id mints one before its gate, so the gate is
    asked about the queue the create then makes.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def connect(self, consumer):
        await consumer.connector.connect()

    @pytest.fixture(autouse=True)
    def minted(self, mocker, consumer, mock_channel_context, mock_chan, mock_queue):
        mint = mocker.patch.object(dqc_module, "uuid")
        mint.uuid4.return_value = _MINTED_QUEUE_ID
        mock_chan.declare_queue.return_value = mock_queue
        mocker.patch.object(consumer.connector, "get_exchange")

    @pytest.fixture
    def create_gate(self, mocker):
        return mocker.patch.object(permissions, "raise_if_cant_create_durable_queue")

    async def test_gates_the_minted_id(self, consumer, filter_groups, create_gate):
        await consumer.create_queue(filter_groups)

        create_gate.assert_called_once_with(_MINTED_QUEUE_ID, server_assigned=True)

    async def test_returns_the_id_the_gate_was_asked_about(
        self, consumer, filter_groups, create_gate
    ):
        queue_id, _ = await consumer.create_queue(filter_groups)

        assert queue_id == create_gate.call_args.args[0]

    async def test_declares_the_queue_the_gate_was_asked_about(
        self, consumer, filter_groups, create_gate, mock_chan
    ):
        # The name is derived from the minted id; a create that minted a
        # second id further down would declare a queue nobody checked.
        await consumer.create_queue(filter_groups)

        expected_name = await consumer._queue_name(create_gate.call_args.args[0])
        assert mock_chan.declare_queue.call_args.args[0] == expected_name

    async def test_runs_no_existence_probe(self, consumer, filter_groups, create_gate):
        await consumer.create_queue(filter_groups)

        DurableQueueConsumer.connector.get_temporary_channel.assert_not_called()


@pytest.mark.asyncio
class TestCreateQueueOnAnExistingIdWithPerQueueChecks:
    """
    With per-queue checks on, a create naming another principal's queue is
    refused before the probe, so the caller cannot attach and cannot tell
    that the queue exists.
    """

    @pytest.fixture(autouse=True)
    def refused_for_the_queue(self, mocker, every_channel_source):
        mocker.patch.object(
            _settings_module.settings, "per_queue_permissions_enabled", True
        )
        mocker.patch.object(permissions, "_can_or_raise", _REAL_CAN_OR_RAISE)
        mocker.patch.object(permissions.permissions_client, "can", return_value=False)

    async def test_raises_authorization_error_naming_the_queue(self, consumer):
        with pytest.raises(AuthorizationError) as raised:
            await drive_create(consumer, GATED_QUEUE_ID)

        assert raised.value.user_message == (
            f"Not allowed to create durable queue '{GATED_QUEUE_ID}'"
        )

    async def test_never_runs_the_probe(self, consumer, mock_temp_chan):
        with pytest.raises(AuthorizationError):
            await drive_create(consumer, GATED_QUEUE_ID)

        mock_temp_chan.declare_queue.assert_not_called()

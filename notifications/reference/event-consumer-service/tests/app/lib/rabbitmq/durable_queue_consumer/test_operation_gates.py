# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging

import pytest
import pytest_asyncio
from notification_common.config.common_settings import common_settings
from notification_common.errors.errors import AuthorizationError, UnprocessableError

from app.lib.permissions import permissions
from app.lib.rabbitmq import DurableQueueConsumer
from app.lib.rabbitmq import durable_queue_consumer as dqc_module
from app.lib.rabbitmq import durable_consume
from app.lib.rabbitmq import durable_update as durable_update_module
from tests.fixtures.queue_id_bounds import MALFORMED_QUEUE_IDS, MALFORMED_QUEUE_ID_IDS
from tests.app.lib.rabbitmq.durable_queue_consumer.samples import (
    ATTACHED_LOG_PREFIX,
    CREATED_LOG_PREFIX,
    FOLDER_A,
    GATED_QUEUE_ID,
    drive_create,
    storage_group,
)


@pytest.mark.asyncio
class TestEveryOperationResolvesThroughTheValidatingOverride:
    """
    The id check really is a property of the code, not of a list.

    ``TestGetQueue`` (in ``test_get_and_delete_queue.py``) pins that this
    subclass's override rejects a malformed id, and each entry point's own
    tests pin that a malformed id never reaches the broker. Neither says the
    two are the same check: an operation that resolved its queue through
    ``RabbitMQBase.get_queue`` directly -- the base method, which deliberately
    does NOT apply ``QUEUE_ID_PATTERN``, because the non-durable reconnect path
    shares it -- would satisfy both and still be unvalidated.

    So this asserts the funnel itself: every durable operation on an
    EXISTING queue goes through THIS class's ``get_queue``. Patched on
    ``DurableQueueConsumer`` rather than on the base, so a call that
    resolved through the base would leave the mock uncalled.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def connect(self, consumer):
        await consumer.connector.connect()

    @pytest.fixture
    def override(self, mocker, mock_queue):
        return mocker.patch.object(
            DurableQueueConsumer, "get_queue", return_value=mock_queue
        )

    async def test_consume_resolves_through_it(
        self, consumer, override, mock_consume_delayed, mock_channel_direct
    ):
        async for _ in consumer.consume("test-id"):
            break

        override.assert_awaited_once()

    async def test_consume_with_acks_resolves_through_it(
        self, consumer, override, mock_consume_with_acks, mock_channel_direct
    ):
        generator, _ = await consumer.consume_with_acks("test-id")
        await generator.aclose()

        override.assert_awaited_once()

    async def test_delete_queue_resolves_through_it(
        self, consumer, override, mock_channel_context
    ):
        await consumer.delete_queue("test-id")

        override.assert_awaited_once()

    async def test_update_queue_resolves_through_it(
        self, consumer, override, mock_channel_context, filter_groups, mocker
    ):
        mocker.patch.object(consumer.connector, "get_exchange")

        await consumer.update_queue(
            "test-id", filter_groups, current_filter_groups=filter_groups
        )

        override.assert_awaited_once()

    async def test_update_queue_with_the_management_api_resolves_through_it(
        self,
        consumer,
        override,
        mock_channel_context,
        filter_groups,
        mocker,
        management_api_on,
    ):
        mocker.patch.object(consumer.connector, "get_exchange")
        mocker.patch.object(
            durable_update_module,
            "read_queue_binding_keys",
            autospec=True,
            return_value=frozenset(),
        )

        await consumer.update_queue("test-id", filter_groups, current_filter_groups=[])

        override.assert_awaited_once()


async def _drive_server_assigned_create(consumer, _queue_id):
    await consumer.create_queue([storage_group(FOLDER_A)])


async def _drive_consume(consumer, queue_id):
    async for _ in consumer.consume(queue_id):
        break


async def _drive_consume_with_acks(consumer, queue_id):
    generator, _ = await consumer.consume_with_acks(queue_id)
    await generator.aclose()


async def _drive_update(consumer, queue_id):
    await consumer.update_queue(
        queue_id, [storage_group(FOLDER_A)], current_filter_groups=[]
    )


async def _drive_delete(consumer, queue_id):
    await consumer.delete_queue(queue_id)


#: Every durable operation, as a driver taking the consumer and a queue id.
#: The create operation names an id the broker already holds (the passive
#: probe ``every_channel_source`` sets up succeeds), which is the ensure-exists
#: attach a refused caller must not reach.
_GATED_OPERATIONS = [
    pytest.param(drive_create, id="create"),
    pytest.param(_drive_server_assigned_create, id="create-server-assigned"),
    pytest.param(_drive_consume, id="consume"),
    pytest.param(_drive_consume_with_acks, id="consume-with-acks"),
    pytest.param(_drive_update, id="update"),
    pytest.param(_drive_delete, id="delete"),
]

#: The operations that take a client-supplied id of an existing queue, with
#: the gate each one runs.
_EXISTING_QUEUE_OPERATIONS = [
    pytest.param(_drive_consume, "raise_if_cant_consume_durable", id="consume"),
    pytest.param(
        _drive_consume_with_acks,
        "raise_if_cant_consume_durable",
        id="consume-with-acks",
    ),
    pytest.param(_drive_update, "raise_if_cant_update_durable_queue", id="update"),
    pytest.param(_drive_delete, "raise_if_cant_delete_durable_queue", id="delete"),
]


@pytest.fixture
def refusing_gate(mocker):
    """Every durable gate refuses: they all go through ``_can_or_raise``."""
    return mocker.patch.object(
        permissions, "_can_or_raise", side_effect=AuthorizationError("refused")
    )


@pytest.fixture
def bindings_reader(mocker):
    return mocker.patch.object(
        durable_update_module,
        "read_queue_binding_keys",
        autospec=True,
        return_value=frozenset(),
    )


@pytest.fixture
def lifecycle_logs(caplog):
    """The module's INFO records, where the created and attached lines go."""
    with caplog.at_level(logging.INFO, logger=dqc_module.logger.name):
        yield caplog


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", _GATED_OPERATIONS)
class TestEveryOperationIsRefusedBeforeItTouchesTheBroker:
    """
    A refused durable operation takes nothing and learns nothing.

    Each operation runs its permission check before any channel checkout,
    existence probe, management API read or broker call. So a refusal leaves
    nothing to release, a cancel during the permission round trip leaves
    nothing behind, and a refused caller cannot tell whether the queue
    exists.

    The management API switch is on here, so the update would read the
    queue's bindings if it got past its gate; with the switch off it reads
    nothing at all, and its refusal before the channel checkout is pinned in
    ``test_update_queue_from_client_record.py``.
    """

    @pytest.fixture(autouse=True)
    def refused(
        self, refusing_gate, every_channel_source, bindings_reader, management_api_on
    ):
        pass

    async def test_raises_authorization_error(self, consumer, operation):
        with pytest.raises(AuthorizationError, match="refused"):
            await operation(consumer, GATED_QUEUE_ID)

    async def test_takes_no_pooled_channel(self, consumer, operation):
        with pytest.raises(AuthorizationError):
            await operation(consumer, GATED_QUEUE_ID)

        DurableQueueConsumer.connector.get_channel.assert_not_called()

    async def test_takes_no_direct_channel(self, consumer, operation):
        with pytest.raises(AuthorizationError):
            await operation(consumer, GATED_QUEUE_ID)

        DurableQueueConsumer.connector.get_channel_direct.assert_not_called()

    async def test_runs_no_existence_probe(self, consumer, operation):
        with pytest.raises(AuthorizationError):
            await operation(consumer, GATED_QUEUE_ID)

        DurableQueueConsumer.connector.get_temporary_channel.assert_not_called()

    async def test_declares_nothing(
        self, consumer, operation, mock_chan, mock_temp_chan
    ):
        with pytest.raises(AuthorizationError):
            await operation(consumer, GATED_QUEUE_ID)

        mock_chan.declare_queue.assert_not_called()
        mock_temp_chan.declare_queue.assert_not_called()

    async def test_reads_no_bindings(self, consumer, operation, bindings_reader):
        with pytest.raises(AuthorizationError):
            await operation(consumer, GATED_QUEUE_ID)

        bindings_reader.assert_not_called()

    async def test_writes_no_created_or_attached_line(
        self, consumer, operation, lifecycle_logs
    ):
        with pytest.raises(AuthorizationError):
            await operation(consumer, GATED_QUEUE_ID)

        assert [
            record.getMessage()
            for record in lifecycle_logs.records
            if record.name == dqc_module.logger.name
            and record.getMessage().startswith(
                (CREATED_LOG_PREFIX, ATTACHED_LOG_PREFIX)
            )
        ] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(_drive_consume, id="consume"),
        pytest.param(_drive_consume_with_acks, id="consume-with-acks"),
    ],
)
class TestARefusedConsumeBuildsNoDenialSignal:
    """
    A refused consume builds neither a refusal reporter nor a grant check.

    Both are per-stream work that starts only once the gate has allowed the
    stream, and the principal they are labelled with is resolved only after
    it too. Permissions are on here, so a consume that got past the gate
    would resolve a principal and build both.
    """

    @pytest.fixture(autouse=True)
    def refused(self, mocker, refusing_gate, every_channel_source, bindings_reader):
        mocker.patch.object(common_settings, "permissions_enabled", True)

    @pytest.fixture
    def principal_resolution(self, mocker):
        return mocker.patch.object(
            DurableQueueConsumer,
            "_principal_for_denial_signal",
            return_value="test-principal",
        )

    @pytest.fixture
    def reporter_class(self, mocker):
        return mocker.patch.object(durable_consume, "DurableDenialReporter")

    @pytest.fixture
    def grant_check(self, mocker):
        return mocker.patch.object(durable_consume, "check_storage_grants")

    async def test_resolves_no_principal(
        self, consumer, operation, principal_resolution
    ):
        with pytest.raises(AuthorizationError):
            await operation(consumer, GATED_QUEUE_ID)

        principal_resolution.assert_not_called()

    async def test_builds_no_reporter(
        self, consumer, operation, principal_resolution, reporter_class
    ):
        with pytest.raises(AuthorizationError):
            await operation(consumer, GATED_QUEUE_ID)

        reporter_class.assert_not_called()

    async def test_starts_no_grant_check(
        self, consumer, operation, principal_resolution, grant_check
    ):
        with pytest.raises(AuthorizationError):
            await operation(consumer, GATED_QUEUE_ID)

        grant_check.assert_not_called()


@pytest.mark.asyncio
class TestEveryOperationPassesItsQueueToItsGate:
    """Each gate is asked about exactly the queue the operation then touches."""

    @pytest.mark.parametrize("operation, gate", _EXISTING_QUEUE_OPERATIONS)
    async def test_existing_queue_operations_name_the_queue(
        self, mocker, consumer, every_channel_source, operation, gate
    ):
        # The gate refuses so the operation stops there; only its call matters.
        spy = mocker.patch.object(
            permissions, gate, side_effect=AuthorizationError("refused")
        )

        with pytest.raises(AuthorizationError):
            await operation(consumer, GATED_QUEUE_ID)

        spy.assert_called_once_with(GATED_QUEUE_ID)

    async def test_create_names_the_supplied_queue(
        self, mocker, consumer, every_channel_source
    ):
        spy = mocker.patch.object(
            permissions,
            "raise_if_cant_create_durable_queue",
            side_effect=AuthorizationError("refused"),
        )

        with pytest.raises(AuthorizationError):
            await drive_create(consumer, GATED_QUEUE_ID)

        spy.assert_called_once_with(GATED_QUEUE_ID, server_assigned=False)

    async def test_update_is_not_checked_by_the_create_gate(
        self, mocker, consumer, every_channel_source, bindings_reader
    ):
        # Update has its own gate, so its per-queue refusal says "update".
        # Both gates check create-durable-queues, which is pinned in
        # permissions/test_durable_queue_gates.py.
        mocker.patch.object(
            permissions,
            "raise_if_cant_update_durable_queue",
            side_effect=AuthorizationError("refused"),
        )
        create_gate = mocker.patch.object(
            permissions, "raise_if_cant_create_durable_queue"
        )

        with pytest.raises(AuthorizationError):
            await _drive_update(consumer, GATED_QUEUE_ID)

        create_gate.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS)
@pytest.mark.parametrize("operation, gate", _EXISTING_QUEUE_OPERATIONS)
class TestEveryOperationValidatesBeforeItsGate:
    """
    A malformed id is refused before the permission check, so a gate only
    ever names a well-formed queue. The surfaces in front validate earlier
    still, so this is not visible to a client; it is what lets the per-queue
    resource and the refusal text quote the id as it is.
    """

    async def test_raises_unprocessable(
        self, consumer, every_channel_source, operation, gate, invalid_id
    ):
        with pytest.raises(UnprocessableError, match="Invalid queue_id"):
            await operation(consumer, invalid_id)

    async def test_never_calls_the_gate(
        self, mocker, consumer, every_channel_source, operation, gate, invalid_id
    ):
        spy = mocker.patch.object(permissions, gate)

        with pytest.raises(UnprocessableError):
            await operation(consumer, invalid_id)

        spy.assert_not_called()

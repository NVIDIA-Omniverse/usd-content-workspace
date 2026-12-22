# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
``update_queue`` with the RabbitMQ management API switch off, the product
default: the update trusts the client's ``current_filter_groups`` as its record
of the queue's filters and moves the bindings from the keys that record derives
to the keys ``new_filter_groups`` derives. The switch-on update, which replaces
from the bindings the broker reports, is in ``test_update_queue.py``; the
live-broker arm of both is
``tests/integration_tests/rabbitmq/test_update_durable_queue_bindings.py``.
"""

import logging

import pytest
from notification_common.errors.errors import (
    AuthorizationError,
    BadRequestError,
    QueueNotFoundError,
    UnprocessableError,
)
from notification_common.http_client.http_client import http_client

from app.lib.binding_keys import binding_keys_from_filters
from app.lib.models.filter_group import FilterGroup
from app.lib.permissions import permissions
from app.lib.rabbitmq import DurableQueueConsumer
from app.lib.rabbitmq import durable_update as durable_update_module
from app.lib.rabbitmq.management_api import ManagementApiReadError
from tests.fixtures.queue_id_bounds import MALFORMED_QUEUE_IDS, MALFORMED_QUEUE_ID_IDS
from tests.app.lib.rabbitmq.durable_queue_consumer.samples import (
    FOLDER_A,
    storage_group,
)

# More folders a storage client watches; the first, ``FOLDER_A``, is in
# ``samples.py`` with the shape these share.
_FOLDER_B = "/b/"
_FOLDER_C = "/c/"
_FOLDER_D = "/d/"

_UPDATE_EXCHANGE = "test-exchange"
_UPDATE_QUEUE_ID = "test-id"

# The model accepts a "/" in an event type; key derivation rejects it.
_UNDERIVABLE = FilterGroup(event_type="bad/type", filters=())

# An underivable group in the current set, then in the new set.
_UNDERIVABLE_IN_EITHER_SET = [
    pytest.param([_UNDERIVABLE], [storage_group(FOLDER_A)], id="current"),
    pytest.param([storage_group(FOLDER_A)], [_UNDERIVABLE], id="new"),
]


def _key(folder: str) -> str:
    """The single binding key a STORAGE_CREATED lazy filter on ``folder`` derives."""
    (key,) = binding_keys_from_filters([storage_group(folder)])
    return key


def _bound_keys(queue) -> list[str]:
    return [awaited.args[1] for awaited in queue.bind.await_args_list]


def _unbound_keys(queue) -> list[str]:
    return [awaited.args[1] for awaited in queue.unbind.await_args_list]


@pytest.fixture
def queue(mocker, consumer, mock_queue):
    mocker.patch.object(consumer, "get_queue", return_value=mock_queue)
    return mock_queue


@pytest.fixture
def get_exchange(mocker, consumer):
    return mocker.patch.object(
        consumer.connector, "get_exchange", return_value=_UPDATE_EXCHANGE
    )


@pytest.fixture
def broker_keys(mocker):
    """
    The management API bindings reader, failing if reached: with the switch
    off nothing may call it, and a call that slipped through would fail the
    update rather than pass unnoticed.
    """
    return mocker.patch.object(
        durable_update_module,
        "read_queue_binding_keys",
        autospec=True,
        side_effect=ManagementApiReadError("HTTP 503: must not be read"),
    )


@pytest.fixture
def update(consumer, mock_channel_context, queue, get_exchange, broker_keys):
    async def _update(current_groups, new_groups):
        await consumer.update_queue(
            _UPDATE_QUEUE_ID, new_groups, current_filter_groups=current_groups
        )

    return _update


@pytest.mark.asyncio
class TestUpdateQueue:
    """
    With the switch off, the update binds the keys only the new set derives
    and unbinds the keys only the current set derives, per key. The pre-1.13
    update tests, restored and extended.
    """

    async def test_raises_error_if_not_allowed_to_update_the_queue(
        self, consumer, mocker
    ):
        mocker.patch.object(
            permissions,
            "raise_if_cant_update_durable_queue",
            side_effect=AuthorizationError("pe"),
        )

        with pytest.raises(AuthorizationError, match="pe"):
            await consumer.update_queue(_UPDATE_QUEUE_ID, [], current_filter_groups=[])

    async def test_acquires_from_the_durable_pool(self, update):
        await update([storage_group(FOLDER_A)], [storage_group(_FOLDER_B)])

        # noinspection PyUnresolvedReferences
        DurableQueueConsumer.connector.get_channel.assert_called_once_with(
            durable_pool=True
        )

    async def test_gets_queue_by_id(self, update, consumer, mock_chan):
        await update([storage_group(FOLDER_A)], [storage_group(_FOLDER_B)])

        consumer.get_queue.assert_called_once_with(mock_chan, _UPDATE_QUEUE_ID)

    async def test_binds_the_keys_the_current_set_lacks(self, update, queue):
        await update(
            [storage_group(FOLDER_A, _FOLDER_B)],
            [storage_group(FOLDER_A, _FOLDER_C)],
        )

        assert _bound_keys(queue) == [_key(_FOLDER_C)]

    async def test_unbinds_the_keys_the_new_set_lacks(self, update, queue):
        await update(
            [storage_group(FOLDER_A, _FOLDER_B)],
            [storage_group(FOLDER_A, _FOLDER_C)],
        )

        assert _unbound_keys(queue) == [_key(_FOLDER_B)]

    @pytest.mark.parametrize("broker_call", ["bind", "unbind"])
    async def test_a_key_both_sets_derive_is_not_touched_when_regrouped(
        self, update, queue, broker_call
    ):
        # Per key, not per group: the same folder moves to a group of its own.
        # A diff by group would unbind the key and bind it again.
        await update(
            [storage_group(FOLDER_A, _FOLDER_B)],
            [storage_group(FOLDER_A), storage_group(_FOLDER_B)],
        )

        getattr(queue, broker_call).assert_not_awaited()

    async def test_unbinds_only_the_keys_the_current_set_names(self, update, queue):
        # The accepted trade-off of the default mode: a binding the queue
        # holds that the client's record leaves out is never unbound, because
        # nothing reads the broker's bindings.
        await update([storage_group(FOLDER_A)], [storage_group(_FOLDER_B)])

        assert _unbound_keys(queue) == [_key(FOLDER_A)]

    async def test_binds_every_new_key_from_an_empty_current_set(self, update, queue):
        await update([], [storage_group(FOLDER_A, _FOLDER_B)])

        assert set(_bound_keys(queue)) == {_key(FOLDER_A), _key(_FOLDER_B)}

    async def test_an_empty_current_set_unbinds_nothing(self, update, queue):
        await update([], [storage_group(FOLDER_A)])

        queue.unbind.assert_not_awaited()

    async def test_accepts_an_empty_new_filter_set(self, update, queue):
        # Restored from the pre-1.13 behavior: with the switch off an empty
        # new set is not refused; the update unbinds what the current set
        # names.
        await update([storage_group(FOLDER_A, _FOLDER_B)], [])

        assert _unbound_keys(queue) == [_key(FOLDER_A), _key(_FOLDER_B)]

    async def test_an_empty_new_filter_set_binds_nothing(self, update, queue):
        await update([storage_group(FOLDER_A)], [])

        queue.bind.assert_not_awaited()

    async def test_binds_a_key_the_new_filters_derive_twice_once(self, update, queue):
        await update([], [storage_group(FOLDER_A), storage_group(FOLDER_A)])

        assert _bound_keys(queue) == [_key(FOLDER_A)]

    async def test_unbinds_a_key_the_current_filters_derive_twice_once(
        self, update, queue
    ):
        await update([storage_group(FOLDER_A), storage_group(FOLDER_A)], [])

        assert _unbound_keys(queue) == [_key(FOLDER_A)]

    async def test_equal_sets_skip_the_exchange(self, update, get_exchange):
        # Equal sets return before any AMQP call, so a repeated update cannot
        # fail on the channel either.
        await update([storage_group(FOLDER_A)], [storage_group(FOLDER_A)])

        get_exchange.assert_not_awaited()

    async def test_binds_and_unbinds_on_the_looked_up_exchange(self, update, queue):
        await update([storage_group(FOLDER_A)], [storage_group(_FOLDER_B)])

        awaited = queue.bind.await_args_list + queue.unbind.await_args_list
        assert {call_.args[0] for call_ in awaited} == {_UPDATE_EXCHANGE}

    async def test_binds_every_missing_key_before_unbinding_any_obsolete_key(
        self, update, queue
    ):
        # Bind-first: an update that fails partway leaves the queue holding a
        # superset of the old and new keys, never a subset.
        await update(
            [storage_group(FOLDER_A, _FOLDER_C)],
            [storage_group(_FOLDER_B, _FOLDER_D)],
        )

        broker_calls = [
            name for name, _, _ in queue.mock_calls if name in ("bind", "unbind")
        ]
        assert broker_calls == ["bind", "bind", "unbind", "unbind"]

    async def test_a_failed_bind_leaves_every_old_binding_in_place(self, update, queue):
        queue.bind.side_effect = [None, RuntimeError("bind failed")]

        with pytest.raises(RuntimeError, match="bind failed"):
            await update(
                [storage_group(FOLDER_A)], [storage_group(_FOLDER_B, _FOLDER_D)]
            )

        queue.unbind.assert_not_awaited()

    async def test_never_reads_the_bindings(self, update, broker_keys):
        await update([storage_group(FOLDER_A)], [storage_group(_FOLDER_B)])

        broker_keys.assert_not_called()

    async def test_sends_no_management_api_request(
        self, mocker, consumer, mock_channel_context, queue, get_exchange
    ):
        # The real bindings reader stays in place here, so only the switch
        # keeps the update from reaching it. The update's read goes through
        # the service's shared HTTP session, which records any request.
        shared_session = mocker.MagicMock()
        mocker.patch.object(http_client, "session", shared_session)

        await consumer.update_queue(
            _UPDATE_QUEUE_ID,
            [storage_group(_FOLDER_B)],
            current_filter_groups=[storage_group(FOLDER_A)],
        )

        shared_session.get.assert_not_called()

    async def test_an_unknown_queue_is_not_found(
        self, consumer, mock_channel_context, mocker, broker_keys
    ):
        # With the switch on and the management API down this is INTERNAL;
        # with it off nothing is read first, so the lookup decides.
        mocker.patch.object(
            consumer, "get_queue", side_effect=QueueNotFoundError(_UPDATE_QUEUE_ID)
        )

        with pytest.raises(QueueNotFoundError):
            await consumer.update_queue(
                _UPDATE_QUEUE_ID,
                [storage_group(_FOLDER_B)],
                current_filter_groups=[storage_group(FOLDER_A)],
            )

    async def test_an_unknown_queue_changes_no_binding(
        self, consumer, mock_channel_context, mocker, get_exchange, broker_keys
    ):
        mocker.patch.object(
            consumer, "get_queue", side_effect=QueueNotFoundError(_UPDATE_QUEUE_ID)
        )

        with pytest.raises(QueueNotFoundError):
            await consumer.update_queue(
                _UPDATE_QUEUE_ID,
                [storage_group(_FOLDER_B)],
                current_filter_groups=[storage_group(FOLDER_A)],
            )

        get_exchange.assert_not_awaited()

    @pytest.mark.parametrize("current_groups, new_groups", _UNDERIVABLE_IN_EITHER_SET)
    async def test_an_underivable_group_is_refused(
        self, consumer, mock_channel_context, current_groups, new_groups
    ):
        with pytest.raises(BadRequestError, match="must not contain '/'"):
            await consumer.update_queue(
                _UPDATE_QUEUE_ID, new_groups, current_filter_groups=current_groups
            )

    @pytest.mark.parametrize("current_groups, new_groups", _UNDERIVABLE_IN_EITHER_SET)
    async def test_an_underivable_group_is_refused_before_a_channel_is_taken(
        self, consumer, mock_channel_context, current_groups, new_groups
    ):
        with pytest.raises(BadRequestError):
            await consumer.update_queue(
                _UPDATE_QUEUE_ID, new_groups, current_filter_groups=current_groups
            )

        # noinspection PyUnresolvedReferences
        DurableQueueConsumer.connector.get_channel.assert_not_called()

    async def test_checks_permission_before_deriving_the_keys(
        self, consumer, mock_channel_context, mocker
    ):
        # A refused caller learns nothing about the request's content: the
        # authorization error wins over the underivable group.
        mocker.patch.object(
            permissions,
            "raise_if_cant_update_durable_queue",
            side_effect=AuthorizationError("pe"),
        )

        with pytest.raises(AuthorizationError, match="pe"):
            await consumer.update_queue(
                _UPDATE_QUEUE_ID,
                [storage_group(FOLDER_A)],
                current_filter_groups=[_UNDERIVABLE],
            )

    async def test_a_refused_update_takes_no_channel(
        self, consumer, mock_channel_context, mocker
    ):
        mocker.patch.object(
            permissions,
            "raise_if_cant_update_durable_queue",
            side_effect=AuthorizationError("pe"),
        )

        with pytest.raises(AuthorizationError):
            await consumer.update_queue(
                _UPDATE_QUEUE_ID,
                [storage_group(FOLDER_A)],
                current_filter_groups=[],
            )

        # noinspection PyUnresolvedReferences
        DurableQueueConsumer.connector.get_channel.assert_not_called()

    @pytest.mark.parametrize(
        "invalid_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_a_malformed_id_is_refused_before_the_gate(
        self, consumer, mock_channel_context, mocker, invalid_id
    ):
        gate = mocker.patch.object(permissions, "raise_if_cant_update_durable_queue")

        with pytest.raises(UnprocessableError, match="Invalid queue_id"):
            await consumer.update_queue(
                invalid_id, [storage_group(FOLDER_A)], current_filter_groups=[]
            )

        gate.assert_not_called()

    @pytest.mark.parametrize(
        "invalid_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_a_malformed_id_takes_no_channel(
        self, consumer, mock_channel_context, invalid_id
    ):
        with pytest.raises(UnprocessableError):
            await consumer.update_queue(
                invalid_id, [storage_group(FOLDER_A)], current_filter_groups=[]
            )

        # noinspection PyUnresolvedReferences
        DurableQueueConsumer.connector.get_channel.assert_not_called()


@pytest.mark.asyncio
class TestUpdateQueueLogging:
    """
    The INFO line an update writes with the switch off: the same line, under
    the same logger name, as with it on, carrying counts and never filter
    content.
    """

    async def test_logs_only_the_id_and_the_counts_once(self, update, caplog):
        # The whole message is pinned, so any filter content added to it
        # fails here.
        with caplog.at_level(logging.INFO, logger=durable_update_module.logger.name):
            await update(
                [storage_group(FOLDER_A, _FOLDER_C)],
                [storage_group(FOLDER_A, _FOLDER_B, _FOLDER_D)],
            )

        assert [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("Durable queue filters updated")
        ] == [f"Durable queue filters updated: id={_UPDATE_QUEUE_ID} bound=2 unbound=1"]

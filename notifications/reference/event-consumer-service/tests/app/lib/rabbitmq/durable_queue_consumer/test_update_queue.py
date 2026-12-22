# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging

import pytest
import pytest_asyncio
from notification_common.errors.errors import (
    AuthorizationError,
    BadRequestError,
    QueueNotFoundError,
    UnprocessableError,
)

from app.lib.binding_keys import binding_keys_from_filters
from app.lib.models.filter_group import FilterGroup

from app.lib.permissions import permissions
from app.lib.rabbitmq import DurableQueueConsumer, management_api
from app.lib.rabbitmq import durable_update as durable_update_module
from app.lib.rabbitmq.durable_update import QueueBindingsUnreadableError
from app.lib.rabbitmq.management_api import ManagementApiReadError
from tests.fixtures.queue_id_bounds import MALFORMED_QUEUE_IDS, MALFORMED_QUEUE_ID_IDS
from tests.app.lib.rabbitmq.durable_queue_consumer.samples import (
    FOLDER_A,
    storage_group,
)

# More folders a storage client watches, for the update tests below; the
# first, ``FOLDER_A``, is in ``samples.py`` with the shape these share.
_FOLDER_B = "/b/"
_FOLDER_C = "/c/"
_FOLDER_D = "/d/"

# A routing key the queue holds that no filter group in these tests derives:
# the shape of the incident, a binding added out of band (or by a concurrent
# create) that the client does not know about and so never sends back.
_OUT_OF_BAND_KEY = "out-of-band.binding.key"

_UPDATE_EXCHANGE = "test-exchange"
_UPDATE_QUEUE_ID = "test-id"

# How long an update may take while every connect-time check read slot is
# taken; one that waited for a slot would never finish.
_SLOT_FREE_UPDATE_LIMIT_S = 1.0


def _key(folder: str) -> str:
    """The single binding key a STORAGE_CREATED lazy filter on ``folder`` derives."""
    (key,) = binding_keys_from_filters([storage_group(folder)])
    return key


def _bound_keys(queue) -> list[str]:
    return [awaited.args[1] for awaited in queue.bind.await_args_list]


def _unbound_keys(queue) -> list[str]:
    return [awaited.args[1] for awaited in queue.unbind.await_args_list]


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on")
class TestUpdateQueue:
    """
    With the management API switch on, ``update_queue`` makes the queue's
    argument-less ``events`` bindings equal exactly the keys
    ``new_filter_groups`` derives, diffed against the keys the broker reports
    through the management API reader -- never against anything the client
    says the queue holds. The switch-off update, which diffs against the
    client's ``current_filter_groups``, is in
    ``test_update_queue_from_client_record.py``.

    The reader is mocked here at the module boundary; its own behavior is in
    ``management_api/test_read_queue_binding_keys.py``, and the live-broker arm
    is ``tests/integration_tests/rabbitmq/test_update_durable_queue_bindings.py``.
    An update that diffed against the client's own record of the current
    filters could never pass the out-of-band cases below (a key the queue
    holds that the client never names): nothing would unbind that key.
    """

    @pytest.fixture
    def queue(self, mocker, consumer, mock_queue):
        mocker.patch.object(consumer, "get_queue", return_value=mock_queue)
        return mock_queue

    @pytest.fixture
    def get_exchange(self, mocker, consumer):
        return mocker.patch.object(
            consumer.connector, "get_exchange", return_value=_UPDATE_EXCHANGE
        )

    @pytest.fixture
    def broker_keys(self, mocker):
        """The bindings reader, answering with no keys unless a test says so."""
        return mocker.patch.object(
            durable_update_module,
            "read_queue_binding_keys",
            autospec=True,
            return_value=frozenset(),
        )

    @pytest.fixture
    def update(self, consumer, mock_channel_context, queue, get_exchange, broker_keys):
        async def _update(new_groups, actual_keys=()):
            broker_keys.return_value = frozenset(actual_keys)
            await consumer.update_queue(
                _UPDATE_QUEUE_ID, new_groups, current_filter_groups=[]
            )

        return _update

    async def test_raises_error_if_not_allowed_to_update_the_queue(
        self, consumer, mocker
    ):
        mocker.patch.object(
            permissions,
            "raise_if_cant_update_durable_queue",
            side_effect=AuthorizationError("pe"),
        )

        with pytest.raises(AuthorizationError, match="pe"):
            await consumer.update_queue(
                _UPDATE_QUEUE_ID, [storage_group(FOLDER_A)], current_filter_groups=[]
            )

    async def test_checks_permission_before_refusing_an_empty_filter_set(
        self, consumer, mocker
    ):
        # A caller without the permission learns nothing about the request's
        # shape: the authorization error wins over the empty-list refusal.
        mocker.patch.object(
            permissions,
            "raise_if_cant_update_durable_queue",
            side_effect=AuthorizationError("pe"),
        )

        with pytest.raises(AuthorizationError, match="pe"):
            await consumer.update_queue(_UPDATE_QUEUE_ID, [], current_filter_groups=[])

    async def test_refuses_an_empty_new_filter_set(self, consumer):
        with pytest.raises(UnprocessableError, match="at least one filter group"):
            await consumer.update_queue(_UPDATE_QUEUE_ID, [], current_filter_groups=[])

    async def test_an_empty_new_filter_set_takes_no_channel(
        self, consumer, mock_channel_context, broker_keys
    ):
        with pytest.raises(UnprocessableError):
            await consumer.update_queue(_UPDATE_QUEUE_ID, [], current_filter_groups=[])

        # noinspection PyUnresolvedReferences
        DurableQueueConsumer.connector.get_channel.assert_not_called()

    async def test_an_empty_new_filter_set_never_reads_the_bindings(
        self, consumer, mock_channel_context, broker_keys
    ):
        with pytest.raises(UnprocessableError):
            await consumer.update_queue(_UPDATE_QUEUE_ID, [], current_filter_groups=[])

        broker_keys.assert_not_awaited()

    async def test_reads_the_bindings_through_the_shared_pool(
        self, update, broker_keys
    ):
        # The connect-time checks' own small pool is theirs alone: a user's
        # update must not wait behind a burst of them. The default
        # (dedicated_pool=False) reads through the shared HTTP session; see
        # TestReadPoolSelection in ``management_api/test_sessions.py``.
        await update([storage_group(FOLDER_A)])

        broker_keys.assert_awaited_once_with(f"event-queue:{_UPDATE_QUEUE_ID}")

    @pytest_asyncio.fixture
    async def every_check_read_slot_taken(self):
        """Take every connect-time check read slot, as a burst of checks would."""
        await management_api.close_session()
        slots = management_api.get_check_read_slots()
        for _ in range(management_api._MAX_CONNECTIONS):
            await slots.acquire()
        yield
        await management_api.close_session()

    async def test_reads_the_bindings_while_every_check_read_slot_is_taken(
        self, update, broker_keys, every_check_read_slot_taken
    ):
        # The slots queue the connect-time checks; a user's update never waits
        # behind them. An update that took a slot would hang here until the
        # bound below ends it.
        async with asyncio.timeout(_SLOT_FREE_UPDATE_LIMIT_S):
            await update([storage_group(FOLDER_A)])

        broker_keys.assert_awaited_once()

    async def test_an_underivable_group_is_refused_before_a_channel_is_taken(
        self, consumer, mock_channel_context, broker_keys
    ):
        # The model accepts a "/" in an event type; key derivation rejects it.
        underivable = FilterGroup(event_type="bad/type", filters=())

        with pytest.raises(BadRequestError, match="must not contain '/'"):
            await consumer.update_queue(
                _UPDATE_QUEUE_ID, [underivable], current_filter_groups=[]
            )

        # noinspection PyUnresolvedReferences
        DurableQueueConsumer.connector.get_channel.assert_not_called()

    async def test_acquires_from_the_durable_pool(self, update):
        await update([storage_group(FOLDER_A)])

        # noinspection PyUnresolvedReferences
        DurableQueueConsumer.connector.get_channel.assert_called_once_with(
            durable_pool=True
        )

    async def test_gets_queue_by_id(self, update, consumer, mock_chan):
        await update([storage_group(FOLDER_A)])

        consumer.get_queue.assert_called_once_with(mock_chan, _UPDATE_QUEUE_ID)

    async def test_reads_the_bindings_of_the_queue_the_id_names(
        self, update, broker_keys
    ):
        # The reader takes the broker name, not the client-facing id: the
        # management API lists bindings by the queue's real name.
        await update([storage_group(FOLDER_A)])

        broker_keys.assert_awaited_once_with(f"event-queue:{_UPDATE_QUEUE_ID}")

    async def test_reads_the_bindings_under_the_name_get_queue_resolves(
        self,
        consumer,
        mock_channel_context,
        mock_chan,
        mock_queue,
        get_exchange,
        broker_keys,
    ):
        # The real lookup runs here, so the name it declares the queue by is
        # the one the read has to have used: two names derived two ways would
        # read one queue's bindings and change another's.
        await consumer.update_queue(
            _UPDATE_QUEUE_ID, [storage_group(FOLDER_A)], current_filter_groups=[]
        )

        declared_name = mock_chan.declare_queue.call_args.args[0]
        broker_keys.assert_awaited_once_with(declared_name)

    async def test_reads_the_bindings_before_taking_a_channel(
        self, consumer, mock_channel_context, queue, get_exchange, broker_keys
    ):
        # No durable-pool channel is held across the HTTP read, which can take
        # seconds.
        order = []
        # noinspection PyUnresolvedReferences
        get_channel = DurableQueueConsumer.connector.get_channel
        lent = get_channel.return_value

        def _record_channel(*_args, **_kwargs):
            order.append("channel")
            return lent

        def _record_read(_queue_name):
            order.append("read")
            return frozenset()

        get_channel.side_effect = _record_channel
        broker_keys.side_effect = _record_read

        await consumer.update_queue(
            _UPDATE_QUEUE_ID, [storage_group(FOLDER_A)], current_filter_groups=[]
        )

        assert order == ["read", "channel"]

    @pytest.mark.parametrize(
        "invalid_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_a_malformed_id_is_refused_before_the_read(
        self, consumer, mock_channel_context, broker_keys, invalid_id
    ):
        # The name is built and sent to the management API before the lookup
        # that would otherwise have validated the id.
        with pytest.raises(UnprocessableError, match="Invalid queue_id"):
            await consumer.update_queue(
                invalid_id, [storage_group(FOLDER_A)], current_filter_groups=[]
            )

        broker_keys.assert_not_awaited()

    @pytest.mark.parametrize(
        "invalid_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_a_malformed_id_takes_no_channel(
        self, consumer, mock_channel_context, broker_keys, invalid_id
    ):
        with pytest.raises(UnprocessableError):
            await consumer.update_queue(
                invalid_id, [storage_group(FOLDER_A)], current_filter_groups=[]
            )

        # noinspection PyUnresolvedReferences
        DurableQueueConsumer.connector.get_channel.assert_not_called()

    async def test_an_unknown_queue_is_not_found(
        self, consumer, mock_channel_context, mocker, broker_keys
    ):
        # With the management API up, the listing for a missing queue is
        # empty, and the lookup that follows reports the queue missing.
        mocker.patch.object(
            consumer, "get_queue", side_effect=QueueNotFoundError(_UPDATE_QUEUE_ID)
        )

        with pytest.raises(QueueNotFoundError):
            await consumer.update_queue(
                _UPDATE_QUEUE_ID, [storage_group(FOLDER_A)], current_filter_groups=[]
            )

    async def test_an_unknown_queue_changes_no_binding(
        self, consumer, mock_channel_context, mocker, get_exchange, broker_keys
    ):
        mocker.patch.object(
            consumer, "get_queue", side_effect=QueueNotFoundError(_UPDATE_QUEUE_ID)
        )

        with pytest.raises(QueueNotFoundError):
            await consumer.update_queue(
                _UPDATE_QUEUE_ID, [storage_group(FOLDER_A)], current_filter_groups=[]
            )

        get_exchange.assert_not_awaited()

    async def test_an_unknown_queue_with_the_api_down_is_unreadable(
        self, consumer, mock_channel_context, mocker, broker_keys
    ):
        # The read comes first, so a failed read wins over the lookup: the
        # client is told to retry, not that the queue is missing.
        mocker.patch.object(
            consumer, "get_queue", side_effect=QueueNotFoundError(_UPDATE_QUEUE_ID)
        )
        broker_keys.side_effect = ManagementApiReadError("HTTP 503: down")

        with pytest.raises(QueueBindingsUnreadableError):
            await consumer.update_queue(
                _UPDATE_QUEUE_ID, [storage_group(FOLDER_A)], current_filter_groups=[]
            )

    async def test_ignores_the_clients_current_filter_groups(
        self, consumer, mock_channel_context, queue, get_exchange, broker_keys
    ):
        # The client's record names a key the broker does not report: diffing
        # against it would unbind that key. Only the broker's keys count.
        broker_keys.return_value = frozenset({_key(FOLDER_A)})

        await consumer.update_queue(
            _UPDATE_QUEUE_ID,
            [storage_group(_FOLDER_B)],
            current_filter_groups=[storage_group(_FOLDER_C)],
        )

        assert _unbound_keys(queue) == [_key(FOLDER_A)]

    async def test_unbinds_a_binding_the_client_never_named(self, update, queue):
        # The incident: the queue holds a key the new filters do not derive
        # and the client has no record of. Diffing against the client's own
        # record left it bound forever.
        await update(
            [storage_group(FOLDER_A, _FOLDER_B)],
            actual_keys={_OUT_OF_BAND_KEY, _key(FOLDER_A)},
        )

        assert _unbound_keys(queue) == [_OUT_OF_BAND_KEY]

    async def test_keeps_a_binding_the_new_filters_still_derive(self, update, queue):
        await update(
            [storage_group(FOLDER_A, _FOLDER_B)],
            actual_keys={_OUT_OF_BAND_KEY, _key(FOLDER_A)},
        )

        assert _key(FOLDER_A) not in _unbound_keys(queue)

    async def test_binds_only_the_keys_the_queue_lacks(self, update, queue):
        await update(
            [storage_group(FOLDER_A, _FOLDER_B)],
            actual_keys={_OUT_OF_BAND_KEY, _key(FOLDER_A)},
        )

        assert _bound_keys(queue) == [_key(_FOLDER_B)]

    async def test_binds_every_key_of_a_queue_that_holds_none(self, update, queue):
        await update([storage_group(FOLDER_A, _FOLDER_B)])

        assert set(_bound_keys(queue)) == {_key(FOLDER_A), _key(_FOLDER_B)}

    async def test_binds_a_key_the_new_filters_derive_twice_once(self, update, queue):
        await update([storage_group(FOLDER_A), storage_group(FOLDER_A)])

        assert _bound_keys(queue) == [_key(FOLDER_A)]

    @pytest.mark.parametrize("broker_call", ["bind", "unbind"])
    async def test_a_queue_already_holding_exactly_the_new_keys_is_not_touched(
        self, update, queue, broker_call
    ):
        await update(
            [storage_group(FOLDER_A, _FOLDER_B)],
            actual_keys={_key(FOLDER_A), _key(_FOLDER_B)},
        )

        getattr(queue, broker_call).assert_not_awaited()

    async def test_a_queue_already_holding_exactly_the_new_keys_skips_the_exchange(
        self, update, get_exchange
    ):
        # Equal sets return before any AMQP call, so a repeated update cannot
        # fail on the channel either.
        await update(
            [storage_group(FOLDER_A, _FOLDER_B)],
            actual_keys={_key(FOLDER_A), _key(_FOLDER_B)},
        )

        get_exchange.assert_not_awaited()

    async def test_binds_and_unbinds_on_the_looked_up_exchange(self, update, queue):
        await update([storage_group(_FOLDER_B)], actual_keys={_key(FOLDER_A)})

        awaited = queue.bind.await_args_list + queue.unbind.await_args_list
        assert {call_.args[0] for call_ in awaited} == {_UPDATE_EXCHANGE}

    async def test_binds_every_missing_key_before_unbinding_any_obsolete_key(
        self, update, queue
    ):
        # Bind-first: an update that fails partway leaves the queue holding a
        # superset of the old and new keys, never a subset.
        await update(
            [storage_group(_FOLDER_B, _FOLDER_D)],
            actual_keys={_key(FOLDER_A), _key(_FOLDER_C)},
        )

        broker_calls = [
            name for name, _, _ in queue.mock_calls if name in ("bind", "unbind")
        ]
        assert broker_calls == ["bind", "bind", "unbind", "unbind"]

    async def test_binds_in_the_order_the_filters_derive_the_keys(self, update, queue):
        groups = [storage_group(_FOLDER_C, _FOLDER_B, _FOLDER_D)]
        derived = binding_keys_from_filters(groups)
        # Guards the assertion: a derivation that happened to come out sorted
        # could not tell first-seen order from sorted order.
        assert derived != sorted(derived)

        await update(groups)

        assert _bound_keys(queue) == derived

    async def test_unbinds_obsolete_keys_in_sorted_order(self, update, queue):
        # Six keys, so a set's own iteration order is vanishingly unlikely to
        # come out sorted by accident and hide an implementation that does not
        # sort.
        obsolete = [f"obsolete.key.{index}" for index in range(6)]

        await update([storage_group(FOLDER_A)], actual_keys=obsolete)

        assert _unbound_keys(queue) == sorted(obsolete)

    async def test_a_failed_bind_leaves_every_old_binding_in_place(self, update, queue):
        # The superset guarantee in its failure form: the update dies on its
        # second bind, and nothing has been unbound yet.
        queue.bind.side_effect = [None, RuntimeError("bind failed")]

        with pytest.raises(RuntimeError, match="bind failed"):
            await update(
                [storage_group(_FOLDER_B, _FOLDER_D)],
                actual_keys={_key(FOLDER_A)},
            )

        queue.unbind.assert_not_awaited()

    async def test_a_failed_read_raises_queue_bindings_unreadable(
        self, update, broker_keys
    ):
        broker_keys.side_effect = ManagementApiReadError("HTTP 401: the cause")

        with pytest.raises(QueueBindingsUnreadableError):
            await update([storage_group(FOLDER_A)])

    @pytest.mark.parametrize("broker_call", ["bind", "unbind"])
    async def test_a_failed_read_changes_nothing(
        self, update, broker_keys, queue, broker_call
    ):
        broker_keys.side_effect = ManagementApiReadError("HTTP 401: the cause")

        with pytest.raises(QueueBindingsUnreadableError):
            await update([storage_group(FOLDER_A)])

        getattr(queue, broker_call).assert_not_awaited()

    async def test_a_failed_read_takes_no_channel(self, update, broker_keys):
        broker_keys.side_effect = ManagementApiReadError("HTTP 401: the cause")

        with pytest.raises(QueueBindingsUnreadableError):
            await update([storage_group(FOLDER_A)])

        # noinspection PyUnresolvedReferences
        DurableQueueConsumer.connector.get_channel.assert_not_called()

    async def test_a_failed_read_keeps_the_cause_for_the_log(self, update, broker_keys):
        broker_keys.side_effect = ManagementApiReadError("HTTP 401: the cause")

        with pytest.raises(QueueBindingsUnreadableError) as raised:
            await update([storage_group(FOLDER_A)])

        assert "HTTP 401: the cause" in str(raised.value)

    async def test_a_failed_read_tells_the_client_nothing_was_changed(
        self, update, broker_keys
    ):
        broker_keys.side_effect = ManagementApiReadError("HTTP 401: the cause")

        with pytest.raises(QueueBindingsUnreadableError) as raised:
            await update([storage_group(FOLDER_A)])

        assert "nothing was changed" in raised.value.user_message

    async def test_a_failed_read_keeps_the_cause_out_of_the_client_message(
        self, update, broker_keys
    ):
        # The cause names the management API's host and status, which are
        # operator detail; the client message is generic retry guidance.
        broker_keys.side_effect = ManagementApiReadError("HTTP 401: the cause")

        with pytest.raises(QueueBindingsUnreadableError) as raised:
            await update([storage_group(FOLDER_A)])

        assert "the cause" not in raised.value.user_message


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on")
class TestUpdateQueueLogging:
    """
    The INFO line an update writes carries counts, never filter content: the
    filter groups name the client's resources (its folder paths). The switch
    is on here; the switch-off line is pinned in
    ``test_update_queue_from_client_record.py``.
    """

    @pytest.fixture
    def update_records(
        self, consumer, mock_channel_context, mock_queue, mocker, caplog
    ):
        mocker.patch.object(consumer, "get_queue", return_value=mock_queue)
        mocker.patch.object(consumer.connector, "get_exchange")
        mocker.patch.object(
            durable_update_module,
            "read_queue_binding_keys",
            autospec=True,
            return_value=frozenset({_OUT_OF_BAND_KEY, _key(FOLDER_A)}),
        )

        async def _run():
            with caplog.at_level(
                logging.INFO, logger=durable_update_module.logger.name
            ):
                await consumer.update_queue(
                    _UPDATE_QUEUE_ID,
                    [storage_group(FOLDER_A, _FOLDER_B)],
                    current_filter_groups=[],
                )
            return [
                record
                for record in caplog.records
                if record.getMessage().startswith("Durable queue filters updated")
            ]

        return _run

    async def test_logs_only_the_id_and_the_counts_once(self, update_records):
        # The whole message is pinned, so any filter content added to it
        # fails here.
        records = await update_records()

        assert [record.getMessage() for record in records] == [
            f"Durable queue filters updated: id={_UPDATE_QUEUE_ID} bound=1 unbound=1"
        ]

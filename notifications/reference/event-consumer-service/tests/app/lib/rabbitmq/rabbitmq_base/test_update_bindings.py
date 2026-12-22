# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging

import pytest
import pytest_asyncio
from notification_common.errors.errors import BadRequestError
from notification_common.storage.event_types import STORAGE_CREATED

from app.lib.models.filter_group import FilterGroup
from app.lib.rabbitmq import rabbitmq_base
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.app.lib.rabbitmq.rabbitmq_base.samples import (
    SENTINEL_FOLDER,
    SENTINEL_FOLDER_B,
    binding_key,
    storage_group,
    texts,
)

# Folders a storage client watches. Storage filter groups only accept
# STARTS_WITH_LAZY / STARTS_WITH_GREEDY folder filters (ending in "/"), so
# these are the shapes a real storage client sends.
_FOLDER_A = "/a/"
_FOLDER_B = "/b/"
_FOLDER_C = "/c/"
_FOLDER_D = "/d/"

_UPDATE_EXCHANGE = "test-exchange"


def _bound_keys(queue) -> list[str]:
    return [awaited.args[1] for awaited in queue.bind.await_args_list]


def _unbound_keys(queue) -> list[str]:
    return [awaited.args[1] for awaited in queue.unbind.await_args_list]


@pytest.mark.asyncio
class TestUpdateBindings:
    """
    ``_update_bindings`` moves a queue from the keys the current groups derive
    to the keys the new groups derive: it binds exactly the keys only the new
    side derives and unbinds exactly the keys only the current side derives.

    The groups here are real ``FilterGroup``s run through the real
    ``binding_keys_from_filters``, because the defect this pins lived in how
    groups map to keys: a diff taken per group unbinds a key that a kept filter
    still derives whenever the client regroups its filters. Each overlap case
    below (grow, shrink, shared key, regrouped, duplicate key, underivable
    group in both sets) failed when the method was put back to that per-group
    set difference. The disjoint-replacement, exchange and ordering cases pass
    under either diff; they pin what the key-level diff must keep doing. The
    live-broker arm, which checks that the resulting bindings route events, is
    ``tests/integration_tests/rabbitmq/test_update_bindings.py``.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def connect(self):
        await RabbitMQBase.connector.connect()

    @pytest_asyncio.fixture
    async def get_exchange(self, mocker):
        return mocker.patch.object(
            RabbitMQBase.connector, "get_exchange", return_value=_UPDATE_EXCHANGE
        )

    @pytest_asyncio.fixture
    async def update(self, get_exchange, mock_chan, mock_queue):
        async def _update(current_groups, new_groups):
            await RabbitMQBase._update_bindings(
                mock_chan, mock_queue, current_groups, new_groups
            )

        return _update

    async def test_does_nothing_if_bindings_are_empty(self, mock_chan, mock_queue):
        assert (
            await RabbitMQBase._update_bindings(mock_chan, mock_queue, [], []) is None
        )

    async def test_adding_a_folder_to_a_group_binds_only_that_folder(
        self, update, mock_queue
    ):
        await update([storage_group(_FOLDER_A)], [storage_group(_FOLDER_A, _FOLDER_B)])

        assert set(_bound_keys(mock_queue)) == {binding_key(_FOLDER_B)}

    async def test_adding_a_folder_to_a_group_unbinds_nothing(self, update, mock_queue):
        # The group-per-event-type shape: adding a folder replaces the group,
        # but the folder it already held must stay bound.
        await update([storage_group(_FOLDER_A)], [storage_group(_FOLDER_A, _FOLDER_B)])

        mock_queue.unbind.assert_not_awaited()

    async def test_dropping_a_folder_from_a_group_unbinds_only_that_folder(
        self, update, mock_queue
    ):
        await update([storage_group(_FOLDER_A, _FOLDER_B)], [storage_group(_FOLDER_A)])

        assert set(_unbound_keys(mock_queue)) == {binding_key(_FOLDER_B)}

    async def test_removing_a_group_keeps_a_key_another_group_still_derives(
        self, update, mock_queue
    ):
        # Both sides derive exactly the keys for A and B, so the removed
        # group's key for A is still wanted by the group that stays.
        shared = storage_group(_FOLDER_A, _FOLDER_B)

        await update([storage_group(_FOLDER_A), shared], [shared])

        mock_queue.unbind.assert_not_awaited()

    @pytest.mark.parametrize("broker_call", ["bind", "unbind"])
    async def test_regrouping_the_same_filters_makes_no_binding_change(
        self, update, mock_queue, broker_call
    ):
        await update(
            [storage_group(_FOLDER_A, _FOLDER_B)],
            [storage_group(_FOLDER_A), storage_group(_FOLDER_B)],
        )

        getattr(mock_queue, broker_call).assert_not_awaited()

    async def test_regrouping_the_same_filters_skips_the_exchange_lookup(
        self, update, get_exchange
    ):
        # Equal key sets return before any broker call, so a no-op update
        # cannot fail on the channel either.
        await update(
            [storage_group(_FOLDER_A, _FOLDER_B)],
            [storage_group(_FOLDER_A), storage_group(_FOLDER_B)],
        )

        get_exchange.assert_not_awaited()

    @pytest.mark.parametrize(
        "new_groups",
        [
            pytest.param([storage_group(_FOLDER_A, _FOLDER_A)], id="same-filter"),
            # Event types are case-folded into the key, so a group spelled in
            # upper case derives the same key for the same folder.
            pytest.param(
                [
                    storage_group(_FOLDER_A),
                    storage_group(_FOLDER_A, event_type=STORAGE_CREATED.upper()),
                ],
                id="case-folded-event-type",
            ),
        ],
    )
    async def test_binds_a_key_the_new_side_derives_twice_once(
        self, update, mock_queue, new_groups
    ):
        await update([storage_group(_FOLDER_B)], new_groups)

        assert _bound_keys(mock_queue) == [binding_key(_FOLDER_A)]

    async def test_unbinds_a_key_the_current_side_derives_twice_once(
        self, update, mock_queue
    ):
        await update([storage_group(_FOLDER_A, _FOLDER_A)], [storage_group(_FOLDER_B)])

        assert _unbound_keys(mock_queue) == [binding_key(_FOLDER_A)]

    async def test_replacing_a_folder_binds_the_new_folder(self, update, mock_queue):
        await update([storage_group(_FOLDER_A)], [storage_group(_FOLDER_B)])

        assert set(_bound_keys(mock_queue)) == {binding_key(_FOLDER_B)}

    async def test_replacing_a_folder_unbinds_the_old_folder(self, update, mock_queue):
        await update([storage_group(_FOLDER_A)], [storage_group(_FOLDER_B)])

        assert set(_unbound_keys(mock_queue)) == {binding_key(_FOLDER_A)}

    async def test_looks_up_the_exchange_once_on_the_given_channel(
        self, update, get_exchange, mock_chan
    ):
        await update([storage_group(_FOLDER_A)], [storage_group(_FOLDER_B)])

        get_exchange.assert_awaited_once_with(mock_chan)

    async def test_binds_and_unbinds_on_the_looked_up_exchange(
        self, update, mock_queue
    ):
        await update([storage_group(_FOLDER_A)], [storage_group(_FOLDER_B)])

        awaited = mock_queue.bind.await_args_list + mock_queue.unbind.await_args_list
        assert {call_.args[0] for call_ in awaited} == {_UPDATE_EXCHANGE}

    async def test_binds_every_new_key_before_unbinding_any_stale_key(
        self, update, mock_queue
    ):
        # Bind-first means a call failing partway leaves the queue holding a
        # superset of the new keys rather than a subset, so it keeps buffering
        # every wanted event while the client retries.
        await update(
            [storage_group(_FOLDER_A, _FOLDER_C)],
            [storage_group(_FOLDER_B, _FOLDER_D)],
        )

        broker_calls = [
            name for name, _, _ in mock_queue.mock_calls if name in ("bind", "unbind")
        ]
        assert broker_calls == ["bind", "bind", "unbind", "unbind"]

    @pytest.fixture
    def underivable_group(self):
        # The model accepts a "/" in an event type; key derivation rejects it.
        return FilterGroup(event_type="bad/type", filters=())

    @pytest.fixture
    def update_with_underivable_group(self, update, underivable_group):
        # The underivable group sits last on both sides, after a derivable
        # group that adds a folder. An implementation that derives and binds
        # one group at a time binds that folder before it reaches the bad
        # group and raises; with the bad group first it would raise before
        # any bind and be indistinguishable from deriving everything up front.
        # Binding group by group in this order failed the before-any-bind
        # test below.
        async def _update():
            await update(
                [storage_group(_FOLDER_A), underivable_group],
                [storage_group(_FOLDER_A, _FOLDER_B), underivable_group],
            )

        return _update

    async def test_rejects_an_underivable_group_that_is_in_both_sets(
        self, update_with_underivable_group
    ):
        with pytest.raises(BadRequestError, match="must not contain '/'"):
            await update_with_underivable_group()

    async def test_an_underivable_group_rejects_the_update_before_any_bind(
        self, update_with_underivable_group, mock_queue
    ):
        with pytest.raises(BadRequestError):
            await update_with_underivable_group()

        mock_queue.bind.assert_not_awaited()


# --------------------------------------------------------------------------
# Binding keys and resource ids stay out of the log lines (b.ezn)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
class TestUpdateBindingsLog:
    """
    The line written when a queue's bindings change reports how many keys
    are added and removed, not the keys, for the reason the bind line does.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def connect(self, mocker):
        await RabbitMQBase.connector.connect()
        mocker.patch.object(
            RabbitMQBase.connector, "get_exchange", return_value=_UPDATE_EXCHANGE
        )

    @pytest.fixture
    def update_records(self, mock_chan, mock_queue, caplog):
        async def _run():
            with caplog.at_level(logging.DEBUG, logger=rabbitmq_base.logger.name):
                await RabbitMQBase._update_bindings(
                    mock_chan,
                    mock_queue,
                    [storage_group(SENTINEL_FOLDER)],
                    [storage_group(SENTINEL_FOLDER_B)],
                )
            return caplog.records

        return _run

    @pytest.mark.parametrize("folder", [SENTINEL_FOLDER, SENTINEL_FOLDER_B])
    async def test_no_record_carries_a_binding_key(self, update_records, folder):
        records = await update_records()

        assert binding_key(folder) not in texts(records)

    async def test_the_line_counts_the_changes(self, update_records):
        records = await update_records()

        assert "Updating bindings. Adding 1, and removing 1." in [
            r.getMessage() for r in records
        ]

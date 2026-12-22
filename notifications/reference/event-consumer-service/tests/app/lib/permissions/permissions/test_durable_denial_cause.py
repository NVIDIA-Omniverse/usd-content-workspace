# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from notification_common.storage.event_types import STORAGE_CREATED, STORAGE_DIR_DELETED

from app.lib.permissions import permissions
from app.lib.permissions.permissions import (
    DurableDenialReason,
    can_consume_durable_queue_event,
    can_consume_durable_storage_action,
    durable_denial_cause,
    durable_storage_action,
    permissions_client,
)
from tests.app.lib.permissions.permissions.samples import (
    CONFIGURED_ACTION,
    CONFIGURED_EVENT_TYPE_SPELLINGS,
    DURABLE_ACTION_SPELLINGS,
    DURABLE_STORAGE_ACTIONS,
    RESPELLINGS,
    STORAGE_EVENT_SPELLINGS,
    UNCONFIGURED_EVENT_TYPE,
)


@pytest.fixture
def unmapped_storage_type(mocker):
    """
    Drop ``STORAGE_DIR_DELETED`` from the durable action table, so it reaches
    the fail-closed tail of ``can_do_something_event_specific``. No storage
    type is unmapped with today's table.
    """
    table = {
        event_type: action
        for event_type, action in permissions._DURABLE_STORAGE_EVENT_ACTIONS.items()
        if event_type != STORAGE_DIR_DELETED
    }
    mocker.patch.object(permissions, "_DURABLE_STORAGE_EVENT_ACTIONS", table)
    return STORAGE_DIR_DELETED


@pytest.mark.asyncio
class TestCanConsumeDurableStorageAction:
    """
    The one place the durable storage grant is asked for: the per-event check
    and the connect-time grant check both call it.
    """

    @pytest.mark.parametrize("_event_type, action", DURABLE_STORAGE_ACTIONS)
    async def test_asks_for_the_action_with_no_resource(
        self, mocker, _event_type, action
    ):
        can = mocker.patch.object(permissions_client, "can", return_value=True)

        await can_consume_durable_storage_action(action)

        can.assert_awaited_once_with(action)

    @pytest.mark.parametrize("answer", [True, False])
    async def test_returns_the_permission_services_answer(self, mocker, answer):
        mocker.patch.object(permissions_client, "can", return_value=answer)

        assert await can_consume_durable_storage_action(CONFIGURED_ACTION) is answer

    @pytest.mark.parametrize("event_type, action", DURABLE_STORAGE_ACTIONS)
    async def test_the_per_event_check_asks_through_it(
        self, mocker, event_type, action
    ):
        helper = mocker.patch.object(
            permissions, "can_consume_durable_storage_action", return_value=True
        )

        await can_consume_durable_queue_event({"event_type": event_type})

        helper.assert_awaited_once_with(action)

    async def test_the_per_event_check_returns_its_answer(self, mocker):
        mocker.patch.object(
            permissions, "can_consume_durable_storage_action", return_value=False
        )

        assert (
            await can_consume_durable_queue_event({"event_type": STORAGE_CREATED})
            is False
        )


class TestDurableStorageAction:
    @pytest.mark.parametrize("event_type, action", DURABLE_STORAGE_ACTIONS)
    def test_returns_the_action_for_each_storage_type(self, event_type, action):
        assert durable_storage_action(event_type) == action

    @pytest.mark.parametrize("event_type", [UNCONFIGURED_EVENT_TYPE, None])
    def test_returns_none_for_a_type_outside_the_table(self, event_type):
        assert durable_storage_action(event_type) is None


class TestDurableDenialCause:
    # A spelling variant of a type is classified as that type.
    @pytest.mark.parametrize("event_type, action", DURABLE_ACTION_SPELLINGS)
    def test_a_storage_type_is_a_missing_storage_grant_for_its_action(
        self, event_type, action
    ):
        assert durable_denial_cause(event_type) == (
            DurableDenialReason.MISSING_STORAGE_GRANT,
            action,
        )

    @pytest.mark.parametrize("event_type", CONFIGURED_EVENT_TYPE_SPELLINGS)
    def test_a_configured_type_is_a_configured_denial_for_its_action(
        self, configured_event_permission, event_type
    ):
        assert durable_denial_cause(event_type) == (
            DurableDenialReason.CONFIGURED_PERMISSION_DENIED,
            CONFIGURED_ACTION,
        )

    @pytest.mark.parametrize("respell", RESPELLINGS)
    def test_a_storage_type_missing_from_the_table_is_unmapped(
        self, unmapped_storage_type, respell
    ):
        assert durable_denial_cause(respell(unmapped_storage_type)) == (
            DurableDenialReason.UNMAPPED_STORAGE_TYPE,
            None,
        )

    @pytest.mark.parametrize("event_type", [UNCONFIGURED_EVENT_TYPE, None])
    def test_an_unconfigured_non_storage_type_is_unclassified(self, event_type):
        assert durable_denial_cause(event_type) == (
            DurableDenialReason.UNCLASSIFIED,
            None,
        )


class TestDurableDenialReason:
    def test_the_values_are_the_documented_label_values(self):
        # They are the counter's ``reason`` label and the log line's
        # ``reason`` field, which operators search for.
        assert {reason.value for reason in DurableDenialReason} == {
            "missing_storage_grant",
            "configured_permission_denied",
            "unmapped_storage_type",
            "unclassified",
        }


@pytest.mark.asyncio
class TestDurableDenialCauseAgreesWithTheDecision:
    """
    The classifier restates which branch of ``can_consume_durable_queue_event``
    refused an event. These run the real decision with every grant refused and
    check the classifier names the action that decision asked for, so a
    mapping changed in only one of the two places fails here. They do so for
    each type and for spellings routing treats as that type, so a spelling
    rule applied in only one of the two places fails here too.
    """

    @pytest.fixture
    def refused_can(self, mocker):
        return mocker.patch.object(permissions_client, "can", return_value=False)

    @pytest.mark.parametrize("event_type", STORAGE_EVENT_SPELLINGS)
    async def test_a_storage_type_is_refused(self, refused_can, event_type):
        assert (
            await can_consume_durable_queue_event({"event_type": event_type}) is False
        )

    @pytest.mark.parametrize("event_type", STORAGE_EVENT_SPELLINGS)
    async def test_a_storage_types_action_is_the_one_the_decision_asked_for(
        self, refused_can, event_type
    ):
        await can_consume_durable_queue_event({"event_type": event_type})

        _reason, action = durable_denial_cause(event_type)
        assert refused_can.await_args.args[0] == action

    @pytest.mark.parametrize("event_type", CONFIGURED_EVENT_TYPE_SPELLINGS)
    async def test_a_configured_type_is_refused(
        self, refused_can, configured_event_permission, event_type
    ):
        message = {"event_type": event_type, "resource_id": "r"}

        assert await can_consume_durable_queue_event(message) is False

    @pytest.mark.parametrize("event_type", CONFIGURED_EVENT_TYPE_SPELLINGS)
    async def test_a_configured_types_action_is_the_one_the_decision_asked_for(
        self, refused_can, configured_event_permission, event_type
    ):
        message = {"event_type": event_type, "resource_id": "r"}

        await can_consume_durable_queue_event(message)

        _reason, action = durable_denial_cause(event_type)
        assert refused_can.await_args.args[0] == action

    @pytest.mark.parametrize("respell", RESPELLINGS)
    async def test_an_unmapped_storage_type_is_refused_without_asking(
        self, refused_can, unmapped_storage_type, respell
    ):
        # The classifier names no action for it, and the decision asks for
        # none: the fail-closed tail refuses it outright.
        message = {"event_type": respell(unmapped_storage_type)}

        await can_consume_durable_queue_event(message)

        refused_can.assert_not_awaited()

    @pytest.mark.parametrize("respell", RESPELLINGS)
    async def test_an_unmapped_storage_type_is_refused(
        self, refused_can, unmapped_storage_type, respell
    ):
        message = {"event_type": respell(unmapped_storage_type)}

        assert await can_consume_durable_queue_event(message) is False

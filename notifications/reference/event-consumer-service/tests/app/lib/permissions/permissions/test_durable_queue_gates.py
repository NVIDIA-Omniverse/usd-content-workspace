# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
import pytest_asyncio
from notification_common.errors.errors import AuthorizationError
from notification_common.permissions.models import Resource

from app.config import settings as settings_module
from app.lib.permissions import permissions
from app.lib.permissions.actions import INSPECT_AND_REPLAY_ALL_DLQ
from app.lib.permissions.permissions import _can_or_raise, permissions_client

# Bind the real _can_or_raise at import time. The autouse before_each fixture
# (tests/conftest.py) patches permissions._can_or_raise and permissions_client.can
# for every test, so tests that need the genuine allowed/denied path restore the
# real _can_or_raise and mock only permissions_client.can.
_real_can_or_raise = _can_or_raise


@pytest_asyncio.fixture
async def can_or_raise_func(mocker):
    return mocker.patch.object(permissions, "_can_or_raise")


#: A well-formed durable queue id, as every gate receives it: its caller has
#: already validated it against QUEUE_ID_PATTERN.
QUEUE_ID = "team-b.orders_1"

#: The id a server-assigned create minted before its gate ran.
MINTED_QUEUE_ID = "5f0c1d2e-0000-4000-8000-000000000000"

#: The resource a per-queue check names for QUEUE_ID. Spelled out rather than
#: built from DURABLE_QUEUE_RESOURCE_TYPE: the type is what operators write
#: in their policies, so a change to it must fail here.
QUEUE_RESOURCE = Resource(type="DurableQueue", id=QUEUE_ID)

#: The refusal text a server-assigned create gets with per-queue checks on.
SERVER_ASSIGNED_REFUSAL = (
    "Not allowed to create a durable queue with a server-assigned queue_id. "
    "Supply a queue_id that your permissions allow."
)


@pytest.fixture
def per_queue_off(mocker):
    # Patched on the module's current settings object, which is what the
    # gates read on every call; another test may have reloaded the module
    # since this file imported ``settings``.
    mocker.patch.object(
        settings_module.settings, "per_queue_permissions_enabled", False
    )


@pytest.fixture
def per_queue_on(mocker):
    mocker.patch.object(settings_module.settings, "per_queue_permissions_enabled", True)


def _gate(name):
    """The durable-queue gate called ``name``, looked up when the test runs."""
    return getattr(permissions, name)


#: Each durable-queue gate with the switch off: the arguments it is called
#: with, then the action and refusal text it must hand ``_can_or_raise``.
#: These are the requests and messages every gate made before per-queue
#: checks existed, and a deployment that has not opted in must see exactly
#: them -- in particular, no resource. Update is checked as create.
OFF_MODE_GATES = [
    pytest.param(
        "raise_if_cant_consume_durable",
        (QUEUE_ID,),
        {},
        "consume-durable-queues",
        "Not allowed to consume from durable queue",
        id="consume",
    ),
    pytest.param(
        "raise_if_cant_create_durable_queue",
        (QUEUE_ID,),
        {},
        "create-durable-queues",
        "Not allowed to create durable queues",
        id="create",
    ),
    pytest.param(
        "raise_if_cant_create_durable_queue",
        (MINTED_QUEUE_ID,),
        {"server_assigned": True},
        "create-durable-queues",
        "Not allowed to create durable queues",
        id="create-server-assigned",
    ),
    pytest.param(
        "raise_if_cant_update_durable_queue",
        (QUEUE_ID,),
        {},
        "create-durable-queues",
        "Not allowed to create durable queues",
        id="update",
    ),
    pytest.param(
        "raise_if_cant_delete_durable_queue",
        (QUEUE_ID,),
        {},
        "delete-durable-queues",
        "Not allowed to delete durable queues",
        id="delete",
    ),
]

#: Each durable-queue gate with the switch on: the same action as off, the
#: queue as the resource, and a refusal that names the queue.
ON_MODE_GATES = [
    pytest.param(
        "raise_if_cant_consume_durable",
        "consume-durable-queues",
        f"Not allowed to consume from durable queue '{QUEUE_ID}'",
        id="consume",
    ),
    pytest.param(
        "raise_if_cant_create_durable_queue",
        "create-durable-queues",
        f"Not allowed to create durable queue '{QUEUE_ID}'",
        id="create",
    ),
    pytest.param(
        "raise_if_cant_update_durable_queue",
        "create-durable-queues",
        f"Not allowed to update durable queue '{QUEUE_ID}'",
        id="update",
    ),
    pytest.param(
        "raise_if_cant_delete_durable_queue",
        "delete-durable-queues",
        f"Not allowed to delete durable queue '{QUEUE_ID}'",
        id="delete",
    ),
]


@pytest.mark.asyncio
class TestDurableQueueGatesWithPerQueueChecksOff:
    @pytest.mark.parametrize("gate, args, kwargs, action, message", OFF_MODE_GATES)
    async def test_checks_todays_action_with_todays_message_and_no_resource(
        self, can_or_raise_func, per_queue_off, gate, args, kwargs, action, message
    ):
        await _gate(gate)(*args, **kwargs)

        can_or_raise_func.assert_called_once_with(action, message)

    async def test_server_assigned_create_sends_no_resource(
        self, mocker, per_queue_off
    ):
        # Through the real _can_or_raise: the id this create minted is never
        # sent with the switch off. No surface test covers this case, because
        # each of them names its queue.
        mocker.patch.object(permissions, "_can_or_raise", _real_can_or_raise)
        can = mocker.patch.object(permissions_client, "can", return_value=True)

        await permissions.raise_if_cant_create_durable_queue(
            MINTED_QUEUE_ID, server_assigned=True
        )

        can.assert_called_once_with("create-durable-queues", resource=None)


@pytest.mark.asyncio
class TestDurableQueueGatesWithPerQueueChecksOn:
    @pytest.mark.parametrize("gate, action, message", ON_MODE_GATES)
    async def test_checks_the_action_on_the_named_queue(
        self, can_or_raise_func, per_queue_on, gate, action, message
    ):
        await _gate(gate)(QUEUE_ID)

        can_or_raise_func.assert_called_once_with(
            action, message, resource=QUEUE_RESOURCE
        )

    async def test_server_assigned_create_checks_the_minted_queue(
        self, can_or_raise_func, per_queue_on
    ):
        await permissions.raise_if_cant_create_durable_queue(
            MINTED_QUEUE_ID, server_assigned=True
        )

        can_or_raise_func.assert_called_once_with(
            "create-durable-queues",
            SERVER_ASSIGNED_REFUSAL,
            resource=Resource(type="DurableQueue", id=MINTED_QUEUE_ID),
        )

    async def test_server_assigned_refusal_does_not_quote_the_minted_id(
        self, can_or_raise_func, per_queue_on
    ):
        # The caller never chose that id, so quoting it would only confuse.
        await permissions.raise_if_cant_create_durable_queue(
            MINTED_QUEUE_ID, server_assigned=True
        )

        assert MINTED_QUEUE_ID not in can_or_raise_func.call_args.args[1]

    async def test_reads_the_switch_on_every_call(
        self, mocker, can_or_raise_func, per_queue_on
    ):
        # The switch is read when the gate runs, not captured at import, so
        # turning it off again takes effect on the next call.
        await permissions.raise_if_cant_delete_durable_queue(QUEUE_ID)
        mocker.patch.object(
            settings_module.settings, "per_queue_permissions_enabled", False
        )
        await permissions.raise_if_cant_delete_durable_queue(QUEUE_ID)

        assert can_or_raise_func.call_args_list[-1] == mocker.call(
            "delete-durable-queues", "Not allowed to delete durable queues"
        )


@pytest.mark.asyncio
class TestRaiseIfCantInspectAndReplayAllDlq:
    async def test_calls_can_or_raise_func(self, can_or_raise_func):
        await permissions.raise_if_cant_inspect_and_replay_all_dlq()

        can_or_raise_func.assert_called_once_with(
            "inspect-and-replay-all-dlq",
            "Not allowed to inspect and replay dead-lettered messages",
        )

    async def test_pins_action_constant(self):
        # Pin the name-only action constant so drift in actions.py breaks the
        # test. Combined with the project name "event-consumer-service", this
        # is the cross-repo deployment-config wire contract
        # "event-consumer-service:inspect-and-replay-all-dlq" (t2.bc7.9n.km).
        assert INSPECT_AND_REPLAY_ALL_DLQ == "inspect-and-replay-all-dlq"


@pytest.mark.asyncio
class TestRaiseIfCantInspectAndReplayAllDlqBranches:
    @pytest.fixture
    def mocked_can(self, mocker):
        # Restore the real _can_or_raise (the autouse before_each fixture mocks
        # it) so this exercises the genuine helper path, and mock only the
        # permissions_client.can boundary.
        mocker.patch.object(permissions, "_can_or_raise", _real_can_or_raise)
        return mocker.patch.object(permissions_client, "can")

    async def test_returns_true_and_does_not_raise_when_allowed(self, mocked_can):
        mocked_can.return_value = True

        result = await permissions.raise_if_cant_inspect_and_replay_all_dlq()

        assert result is True

    async def test_checks_the_action_with_no_resource(self, mocked_can):
        mocked_can.return_value = True

        await permissions.raise_if_cant_inspect_and_replay_all_dlq()

        mocked_can.assert_called_once_with("inspect-and-replay-all-dlq", resource=None)

    async def test_stays_deployment_wide_with_per_queue_checks_on(
        self, mocked_can, per_queue_on
    ):
        # The DLQ action covers every queue's dead letters, so per-queue
        # checks never give it a resource.
        mocked_can.return_value = True

        await permissions.raise_if_cant_inspect_and_replay_all_dlq()

        mocked_can.assert_called_once_with("inspect-and-replay-all-dlq", resource=None)

    async def test_raises_authorization_error_when_denied(self, mocked_can):
        mocked_can.return_value = False

        with pytest.raises(
            AuthorizationError,
            match="Not allowed to inspect and replay dead-lettered messages",
        ):
            await permissions.raise_if_cant_inspect_and_replay_all_dlq()


@pytest.mark.asyncio
class TestCanOrRaise:
    """The real ``_can_or_raise``, with only the permissions client mocked."""

    @pytest.fixture
    def mocked_can(self, mocker):
        return mocker.patch.object(permissions_client, "can", return_value=True)

    async def test_forwards_the_resource(self, mocked_can):
        await _real_can_or_raise("an-action", "refused", resource=QUEUE_RESOURCE)

        mocked_can.assert_called_once_with("an-action", resource=QUEUE_RESOURCE)

    async def test_forwards_no_resource_as_none(self, mocked_can):
        # The client sends no resource for None, so this is the request a
        # check without one has always made.
        await _real_can_or_raise("an-action", "refused")

        mocked_can.assert_called_once_with("an-action", resource=None)

    async def test_returns_true_when_allowed(self, mocked_can):
        assert await _real_can_or_raise("an-action", "refused") is True

    async def test_raises_authorization_error_with_the_message_when_refused(
        self, mocked_can
    ):
        mocked_can.return_value = False

        with pytest.raises(AuthorizationError) as raised:
            await _real_can_or_raise("an-action", "refused", resource=QUEUE_RESOURCE)

        assert raised.value.user_message == "refused"

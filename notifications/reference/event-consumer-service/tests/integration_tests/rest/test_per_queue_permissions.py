# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Durable-queue permission checks over REST, from the route down to the
request the permissions client is asked to make.

The real gates and the real ``_can_or_raise`` run; only
``permissions_client.can`` is replaced. With per-queue checks on it refuses
one queue, ``DurableQueue::"<REFUSED_QUEUE_ID>"``, and allows anything else,
which is the shape of a per-queue policy that grants a principal some queues
and not others. Every refusal happens before the broker is reached, so
nothing below the gates needs a broker stub.
"""

import pytest
from notification_common.permissions import permissions_client
from notification_common.permissions.models import Resource

from app.config import settings as settings_module
from app.lib.permissions import permissions
from tests.integration_tests.rest.conftest import serialize_filter_groups

#: The real permission check, captured at import time: the suite's autouse
#: ``before_each`` fixture replaces it for every test.
_REAL_CAN_OR_RAISE = permissions._can_or_raise

#: The queue the policy does not grant.
REFUSED_QUEUE_ID = "team-b.orders"

#: The resource the per-queue check names for it.
REFUSED_RESOURCE = Resource(type="DurableQueue", id=REFUSED_QUEUE_ID)


def _create(client, metadata, filter_groups):
    body = {"queue_id": REFUSED_QUEUE_ID, "filter_groups": filter_groups}
    return client.post("/api/v1beta/queues/durable", json=body, headers=metadata)


def _consume(client, metadata, _filter_groups):
    return client.get(
        f"/api/v1beta/events/stream-durable?queue_id={REFUSED_QUEUE_ID}",
        headers=metadata,
    )


def _update(client, metadata, filter_groups):
    body = {
        "queue_id": REFUSED_QUEUE_ID,
        "current_filter_groups": filter_groups,
        "new_filter_groups": filter_groups,
    }
    return client.patch("/api/v1beta/queues/durable", json=body, headers=metadata)


def _delete(client, metadata, _filter_groups):
    return client.delete(
        f"/api/v1beta/queues/durable?queue_id={REFUSED_QUEUE_ID}", headers=metadata
    )


#: Each durable route, the action it is checked under, and its refusal with
#: per-queue checks on and off. The create names an id that may well exist:
#: the check runs before anything looks, so the answer is the same.
DURABLE_ROUTES = [
    pytest.param(
        _create,
        "create-durable-queues",
        f"Not allowed to create durable queue '{REFUSED_QUEUE_ID}'",
        "Not allowed to create durable queues",
        id="create",
    ),
    pytest.param(
        _consume,
        "consume-durable-queues",
        f"Not allowed to consume from durable queue '{REFUSED_QUEUE_ID}'",
        "Not allowed to consume from durable queue",
        id="consume",
    ),
    pytest.param(
        _update,
        "create-durable-queues",
        f"Not allowed to update durable queue '{REFUSED_QUEUE_ID}'",
        "Not allowed to create durable queues",
        id="update",
    ),
    pytest.param(
        _delete,
        "delete-durable-queues",
        f"Not allowed to delete durable queue '{REFUSED_QUEUE_ID}'",
        "Not allowed to delete durable queues",
        id="delete",
    ),
]


@pytest.fixture
def filter_groups_json(valid_filter_groups):
    return serialize_filter_groups(valid_filter_groups)


@pytest.fixture
def policy(mocker):
    """The permissions client: refuses the one queue, allows anything else."""

    async def _can(_action, resource=None):
        return resource != REFUSED_RESOURCE

    mocker.patch.object(permissions, "_can_or_raise", _REAL_CAN_OR_RAISE)
    return mocker.patch.object(permissions_client, "can", side_effect=_can)


@pytest.fixture
def per_queue_on(mocker):
    mocker.patch.object(settings_module.settings, "per_queue_permissions_enabled", True)


@pytest.fixture
def per_queue_off(mocker):
    mocker.patch.object(
        settings_module.settings, "per_queue_permissions_enabled", False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("route, action, on_message, off_message", DURABLE_ROUTES)
class TestPerQueueChecksOn:
    @pytest.fixture
    def response(
        self, client, metadata, filter_groups_json, policy, per_queue_on, route
    ):
        return route(client, metadata, filter_groups_json)

    async def test_refused_queue_is_403(
        self, response, action, on_message, off_message
    ):
        assert response.status_code == 403

    async def test_refusal_names_the_queue(
        self, response, action, on_message, off_message
    ):
        assert response.json() == {"detail": on_message}

    async def test_checks_the_action_on_the_queue(
        self, response, policy, action, on_message, off_message
    ):
        policy.assert_awaited_once_with(action, resource=REFUSED_RESOURCE)


@pytest.mark.asyncio
@pytest.mark.parametrize("route, action, on_message, off_message", DURABLE_ROUTES)
class TestPerQueueChecksOff:
    """
    With the switch off the checks name no resource, so the per-queue policy
    above never matches them. The client here refuses everything, so each
    route still stops at its gate and the request it made can be read off.
    """

    @pytest.fixture
    def response(
        self, client, metadata, filter_groups_json, policy, per_queue_off, route
    ):
        policy.side_effect = None
        policy.return_value = False
        return route(client, metadata, filter_groups_json)

    async def test_checks_the_action_with_no_resource(
        self, response, policy, action, on_message, off_message
    ):
        policy.assert_awaited_once_with(action, resource=None)

    async def test_refusal_keeps_the_deployment_wide_message(
        self, response, action, on_message, off_message
    ):
        assert response.json() == {"detail": off_message}

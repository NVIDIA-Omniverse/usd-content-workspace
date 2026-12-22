# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Fixtures two or more route test modules use: the channel-pool stats stub, the
gated-route body stubs, and the ``authenticate`` dependency override.
"""

import pytest
from sse_starlette import sse

from app.lib.auth import authenticate
from app.lib.rabbitmq import DurableQueueConsumer, rabbitmq_connector
from app.rest import event_stream_routes
from app.rest.rest_server import rest_server
from notification_common.rabbitmq.rabbitmq_connector import RabbitMQConnector


@pytest.fixture
def patch_pool_stats(mocker):
    """
    Return a callable that stubs the connector's channel-pool stats.

    ``channel_pool_metrics()`` reads ``rabbitmq_connector.pool_stats_by_pool()``
    exactly once and selects that report's non-durable entry, so that is the
    read under test. Both connector accessors are stubbed from the one
    ``make_pool_stats_by_pool(...)`` result -- ``pool_stats_by_pool`` with the
    full two-pool dict and the flat ``pool_stats`` with that dict's non-durable
    entry -- so a test that loads the *durable* pool genuinely proves durable
    usage never reaches the response, rather than passing because the read the
    endpoint happens to perform was left unstubbed.

    ``routes.py`` imports the connector singleton directly, so the patch targets
    that object rather than a module path.
    """

    def _patch(stats_by_pool):
        patched = mocker.patch.object(
            rabbitmq_connector,
            "pool_stats_by_pool",
            return_value=stats_by_pool,
        )
        mocker.patch.object(
            rabbitmq_connector,
            "pool_stats",
            return_value=stats_by_pool.get(RabbitMQConnector.NON_DURABLE_POOL_NAME, {}),
        )
        return patched

    return _patch


@pytest.fixture
def stub_gated_route_bodies(mocker):
    """
    Stub the body of every capacity-gated route so an admitted request
    reaches a real 200 instead of the live RabbitMQ path.

    Admission assertions have to land on a success status, not merely on
    "anything but 503": an unstubbed route raises inside the handler and
    the shared error middleware turns that into a 500, which would satisfy
    a bare ``!= 503`` assertion and hide a gate wired to the wrong surface.

    Returns the stubs by name, so a test can also assert the negative --
    that a refused request reached none of them.
    """

    async def _empty_stream(*_args, **_kwargs):
        async def _no_events():
            # An async generator that yields nothing, so the SSE response
            # completes immediately instead of holding the test client open.
            return
            yield  # pragma: no cover

        return sse.EventSourceResponse(_no_events())

    return {
        "non_durable_events_stream": mocker.patch.object(
            event_stream_routes, "non_durable_events_stream", side_effect=_empty_stream
        ),
        "durable_events_stream": mocker.patch.object(
            event_stream_routes, "durable_events_stream", side_effect=_empty_stream
        ),
        "create_queue": mocker.patch.object(
            DurableQueueConsumer, "create_queue", return_value=("q", False)
        ),
        "delete_queue": mocker.patch.object(DurableQueueConsumer, "delete_queue"),
        "update_queue": mocker.patch.object(DurableQueueConsumer, "update_queue"),
    }


@pytest.fixture
def override_authenticate():
    """
    Replace the ``authenticate`` dependency for one test.

    FastAPI captures the callable in ``Depends(authenticate)`` when the
    route is declared, so patching the module attribute would change
    nothing; ``dependency_overrides`` keyed on the same callable is the
    supported seam. Returns a callable taking an optional ``side_effect``
    and yielding the recording stand-in, and clears the override
    afterwards so it cannot leak into another test.
    """

    def _install(side_effect=None):
        calls = []

        async def _authenticate():
            calls.append(True)
            if side_effect is not None:
                raise side_effect

        rest_server.dependency_overrides[authenticate] = _authenticate
        return calls

    yield _install

    rest_server.dependency_overrides.pop(authenticate, None)

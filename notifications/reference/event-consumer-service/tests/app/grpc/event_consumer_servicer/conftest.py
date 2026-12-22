# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The servicer, its gRPC context, the delivery-limit stub every test in this
package gets, and the patches that two or more of its modules use.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock

from app.grpc import dead_lettered_events_rpc, non_durable_events_rpc
from app.grpc import event_consumer_servicer as servicer_module
from app.grpc.event_consumer_servicer import (
    EventConsumerServicer,
)


@pytest.fixture
def servicer():
    return EventConsumerServicer()


@pytest.fixture
def mock_context():
    ctx = MagicMock()
    ctx.peer.return_value = "ipv4:10.0.0.1:5000"
    ctx.invocation_metadata.return_value = []
    # ``grpc.aio``'s send_initial_metadata is a coroutine, so the realistic
    # drift a servicer would introduce is ``await
    # context.send_initial_metadata(...)``. A bare MagicMock attribute is not
    # awaitable, which would turn that drift into a TypeError inside the RPC
    # rather than a failed "was it sent?" assertion.
    ctx.send_initial_metadata = AsyncMock()
    return ctx


@pytest.fixture(autouse=True)
def delivery_limit_check(mocker):
    """
    The dead-letter browse session's background delivery-limit check,
    replaced for every test in this package so that no
    ManageDeadLetteredEvents test reads a management API or opens the
    module's own HTTP session. The tests of how the session runs it take
    this fixture and give it a body.
    """
    return mocker.patch.object(
        dead_lettered_events_rpc, "warn_if_no_delivery_limit", new_callable=AsyncMock
    )


@pytest.fixture
def patched_authenticate(mocker):
    """
    Replace the entry-point authentication step for one test.

    Patched with one mock on each module that imported the name
    (``event_consumer_servicer``, ``non_durable_events_rpc``,
    ``dead_lettered_events_rpc``), so each RPC's lookup is replaced, and a
    rename of an import fails at the patch site instead of leaving a test
    that silently asserts nothing.
    """

    def _patch(**kwargs):
        authenticate = mocker.patch.object(servicer_module, "authenticate", **kwargs)
        mocker.patch.object(non_durable_events_rpc, "authenticate", authenticate)
        mocker.patch.object(dead_lettered_events_rpc, "authenticate", authenticate)
        return authenticate

    return _patch


@pytest.fixture
def patched_span_attributes(mocker):
    """
    Capture the span attributes an RPC stamps, for one test.

    Patched on the ``common_tracing`` module object, reached through
    ``event_consumer_servicer``'s own alias, so the stamp is replaced for
    every servicer module that calls it through that object
    (``non_durable_events_rpc`` included), and a rename of the import fails
    at the patch site rather than leaving a test that silently asserts
    nothing.
    """
    return mocker.patch.object(
        servicer_module.common_tracing, "add_current_span_attributes"
    )

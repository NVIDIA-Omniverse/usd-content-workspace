# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The guard, its mocked connector and the admission knobs the guard tests share."""

import pytest

from notification_common.config.common_settings import common_settings

from app.config import settings
from app.lib.rabbitmq import stream_memory_cap
from app.lib.rabbitmq.capacity_guard import CapacityGuard


@pytest.fixture
def mock_connector(mocker):
    # Establish the NOT-DRAINING default for every test. The guard reads
    # ``self._connector.draining`` on the non-durable path (Epic 5, Task 2 /
    # SR-6.1), and a bare ``mocker.Mock()`` returns a truthy child Mock for any
    # unset attribute -- so without this every pre-existing non-durable
    # admission row would silently flip to a draining refusal. ``draining`` is a
    # plain bool on ``RabbitMQConnector`` (False until ``begin_draining()``), so
    # the mock mirrors it as a plain False here. The draining rows in
    # ``TestDrainingRefusesAdmission`` opt back in with ``draining = True``.
    connector = mocker.Mock()
    connector.draining = False
    return connector


@pytest.fixture
def guard(mock_connector):
    return CapacityGuard(mock_connector)


@pytest.fixture
def pool_stats_by_pool(make_pool_stats_by_pool):
    """Both pools present, initialized, open, and idle."""
    return make_pool_stats_by_pool()


@pytest.fixture
def set_stream_cap(mocker):
    """
    Return a callable that pins ``memory_safe_stream_cap()`` to a value.

    Patches the operator override, which the cap function honors before it
    reads anything else, so the caller gets exactly the number it asks for.
    That patch also overrides the autouse ``non_binding_stream_memory_cap``
    fixture in ``tests/app/conftest.py`` for the test that asks for it --
    ``mocker`` applies patches in order and the later one wins.

    It sits with the shared fixtures rather than with the cap tests in
    ``test_memory_safe_stream_cap.py`` for the same reason
    ``BINDING_STREAM_CAP`` sits in ``samples.py``: the cap is now the hard
    bound on the non-durable path, so tests throughout this package need it to
    express a non-durable refusal at all.

    :returns: ``set_stream_cap(cap)``, where ``cap`` is a stream count.
    """

    def _set(cap):
        mocker.patch.object(settings.settings, "max_non_durable_streams_per_pod", cap)

    return _set


@pytest.fixture
def set_shed_threshold(mocker):
    """
    Return a callable that pins the re-routable shed threshold to a value.

    Patches the operator override the same way ``set_stream_cap`` does, so the
    two admission knobs are configured through one shape. The value asked for
    is the value ``re_routable_shed_threshold()`` uses only while it sits
    inside ``[soft threshold, hard bound]``; outside that band the clamp moves
    it. So a caller that wants its number to be the shed line picks one
    strictly between the pool's ``max_client_capacity`` and the configured
    cap. The callers that pass a number outside the band
    (``SHED_THRESHOLD_BELOW_EVERY_POOL_BOUND`` and
    ``SHED_THRESHOLD_BELOW_THE_POOL_BOUND`` in ``test_shed_threshold.py``, and
    the clamp rows in ``test_re_routable_shed_threshold.py``) do so to
    exercise the clamp, and the rows there that pass None exercise the unset
    midpoint. This fixture does not re-derive that clamp -- the arithmetic is
    pinned by ``re_routable_shed_threshold()``'s own unit tests.

    :returns: ``set_shed_threshold(threshold)``, where ``threshold`` is a
        stream count.
    """

    def _set(threshold):
        mocker.patch.object(
            settings.settings, "max_re_routable_streams_per_pod", threshold
        )

    return _set


@pytest.fixture
def no_stream_memory_cap(mocker):
    """
    Configure the real "no memory backstop" case, where
    ``memory_safe_stream_cap()`` returns None.

    Reached by clearing the override and configuring an unbounded prefetch,
    which is the production route to a None cap: the per-stream footprint is
    undefined, so no cap can be computed. Driving it through the settings the
    way production would is the point -- a stub returning None would not prove
    the fall-through survives the branch that actually produces it.

    The warn-once cache is cleared on both sides so this neither inherits nor
    leaves behind a suppressed warning for the sibling tests that assert on it.
    """
    mocker.patch.object(settings.settings, "max_non_durable_streams_per_pod", None)
    mocker.patch.object(common_settings, "rabbitmq_channel_prefetch_count", 0)
    stream_memory_cap._warn_unbounded_prefetch_once.cache_clear()
    yield
    stream_memory_cap._warn_unbounded_prefetch_once.cache_clear()

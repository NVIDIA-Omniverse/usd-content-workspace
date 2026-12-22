# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by the ``redis_cache`` test modules in this package."""

import pytest
from redis.asyncio.client import Pipeline

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import redis_cache


@pytest.fixture
def mock_pipeline(mocker):
    """
    Async pipeline mock matching the redis-py shape: staging methods are
    sync MagicMocks, ``execute`` is an AsyncMock returning a 4-tuple
    matching the helper's expected unpack order.
    """
    pipeline = mocker.AsyncMock(spec=Pipeline)
    return pipeline


@pytest.fixture
def mock_redis_client(mocker, mock_pipeline):
    """
    Patch ``redis_client.redis_client`` (the binding the helper reads via
    `redis_client.redis_client.pipeline()`) with a client whose
    `pipeline()` returns the autospec'd pipeline mock.
    """
    client = mocker.MagicMock()
    client.pipeline.return_value = mock_pipeline
    mocker.patch.object(redis_cache.redis_client, "redis_client", client)
    return client


@pytest.fixture(autouse=True)
def redis_enabled(mocker):
    """Default the helper into the enabled-and-clienful happy path."""
    mocker.patch.object(_settings_module.settings, "redis_enabled", True)


@pytest.fixture
def freeze_now(mocker):
    """Pin ``time()`` inside redis_cache so expires_at comparisons are deterministic."""
    mocker.patch.object(redis_cache, "time", return_value=1_000_000.0)
    return 1_000_000.0

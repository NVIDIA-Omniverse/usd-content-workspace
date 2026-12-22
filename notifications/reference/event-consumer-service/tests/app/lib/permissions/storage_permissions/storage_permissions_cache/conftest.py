# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by the storage-permissions cache test modules in this package."""

import asyncio
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from notification_common.http_client.http_client import http_client

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import redis_cache
from app.lib.permissions.storage_permissions import storage_permissions_cache
from app.lib.permissions.storage_permissions.directory_contents import (
    DirectoryContents,
    ListingOutcome,
)

# noinspection PyProtectedMember
from app.lib.permissions.storage_permissions.storage_permissions_cache import _cache_key

from app.lib.permissions.storage_permissions.storage_api import fetch_from_storage_api
from tests.fixtures.mock_http_response import MockHttpResponse
from tests.app.lib.permissions.storage_permissions.storage_permissions_cache.samples import (
    CLIENT_DIR,
    SCOPE_KEY,
)


@pytest.fixture
def mock_fetch(mocker) -> AsyncMock:
    return mocker.patch.object(
        storage_permissions_cache, "_fetch_dir_contents", return_value="fetch-response"
    )


@pytest.fixture
def mock_api_fetch(mocker) -> AsyncMock:
    return mocker.patch.object(
        storage_permissions_cache,
        "fetch_from_storage_api",
        return_value=DirectoryContents(),
    )


@pytest.fixture(autouse=True)
def setup_mocks(mock_fetch, mock_api_fetch, cache_instance):
    yield


@pytest_asyncio.fixture
async def real_storage_fetch(mock_api_fetch, mocker):
    """
    Route ``_fetch_dir_contents`` through the real ``fetch_from_storage_api``
    over a mocked HTTP session, so the cache policy is pinned against the
    status and body the storage API sends rather than against a hand-built
    ``DirectoryContents``.
    """
    mocker.patch.object(
        _settings_module, "storage_endpoint", return_value="storage-endpoint/"
    )
    mock_api_fetch.side_effect = fetch_from_storage_api
    await http_client.open()

    yield

    await http_client.close()


@pytest.fixture
def storage_answers(real_storage_fetch, mocker):
    """
    Make every directory listing answer with ``status`` and ``body``.

    Returns the patched ``session.get``, so a test can count listings.
    """

    def _set(status, body="test-msg"):
        future = asyncio.Future()
        future.set_result(MockHttpResponse(status=status, text=body))
        return mocker.patch.object(http_client.session, "get", return_value=future)

    return _set


@pytest.fixture
def unauthorized_entry(cache_instance):
    """
    Seed the expired unauthorized entry a 403 during initialize() leaves, so
    the next fetch is a recheck.
    """
    entry = DirectoryContents(dir_path=CLIENT_DIR, outcome=ListingOutcome.FORBIDDEN)
    cache_instance[_cache_key(CLIENT_DIR)] = entry
    return entry


class _FakeWriter:
    def __init__(self, scope_key: str = SCOPE_KEY) -> None:
        self.scope_key = scope_key
        self.ops: list[object] = []

    def enqueue(self, op: object) -> None:
        self.ops.append(op)


@pytest.fixture
def writer():
    return _FakeWriter()


@pytest.fixture
def patch_writer_for_op(mocker, writer):
    """
    Patch ``writer_for_op`` on the storage_permissions_cache module
    (the import-bound name used by `_fetch_dir_contents`).
    """
    mocker.patch.object(storage_permissions_cache, "writer_for_op", return_value=writer)
    return writer


@pytest.fixture
def mock_hydrate(mocker) -> AsyncMock:
    """
    Default the hydration helper to a Redis miss so existing test classes
    fall through to the storage-API path unchanged. Individual tests can
    override the return value.
    """
    return mocker.patch.object(
        redis_cache, "hydrate_dir_from_redis", AsyncMock(return_value=None)
    )

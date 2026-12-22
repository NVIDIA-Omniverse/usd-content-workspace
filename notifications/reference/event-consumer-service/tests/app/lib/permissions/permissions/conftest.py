# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by the permissions test modules in this package."""

import pytest
import pytest_asyncio
from notification_common.config.common_settings import common_settings

from app.config.event_permission import EventPermission
from app.config import settings as _settings_module
from app.lib.permissions.permissions import permissions_client
from tests.app.lib.permissions.permissions.samples import (
    CONFIGURED_ACTION,
    CONFIGURED_EVENT_TYPE,
    INTRUDER_HASH_LENGTH,
)


@pytest.fixture(autouse=True)
def enable_permissions(mocker):
    # The split gates two independent backends. ``permissions_enabled`` gates the
    # ``permissions_client.can`` path (read off ``common_settings``); the storage
    # branches of the non-durable path gate on ``storage_permissions_enabled``,
    # read off the consumer-local ``app.config.settings.settings`` singleton,
    # which the storage readers look up on the live module at each call. Enable
    # BOTH by default so tests can override either one in isolation.
    mocker.patch.object(common_settings, "permissions_enabled", True)
    mocker.patch.object(_settings_module.settings, "storage_permissions_enabled", True)


@pytest_asyncio.fixture(autouse=True)
async def clear_cached_func():
    # noinspection PyUnresolvedReferences
    permissions_client._cached_can.cache_clear()


@pytest.fixture
def intruder_hash_length(mocker):
    """
    Routing hashes at ``INTRUDER_HASH_LENGTH``, so the routing intruders route
    as ``STORAGE_CREATED`` whatever the deployment's lengths are.
    """
    mocker.patch.object(
        common_settings, "routing_event_type_hash_length", INTRUDER_HASH_LENGTH
    )
    mocker.patch.object(common_settings, "routing_hash_length", INTRUDER_HASH_LENGTH)


@pytest.fixture
def configured_event_permission(mocker):
    """
    One configured event permission, set on the settings the classifier and
    ``can_do_something_event_specific`` both read, so neither is patched.
    """
    mocker.patch.object(
        _settings_module.settings,
        "event_permissions",
        [EventPermission(event_type=CONFIGURED_EVENT_TYPE, action=CONFIGURED_ACTION)],
    )

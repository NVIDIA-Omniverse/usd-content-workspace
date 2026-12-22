# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by the ``storage_permissions`` test modules in this package."""

from unittest.mock import AsyncMock

import pytest

from app.config import settings as _settings_module
from app.lib.permissions.storage_permissions import storage_permissions
from app.lib.permissions.storage_permissions.directory_contents import DirectoryContents


@pytest.fixture(autouse=True)
def enable_storage_permissions(mocker):
    mocker.patch.object(_settings_module.settings, "storage_permissions_enabled", True)


@pytest.fixture
def rabbitmq_message() -> dict:
    return {
        "message": {"resource_address": "test-address"},
    }


@pytest.fixture
def authorized_dir_contents() -> DirectoryContents:
    return DirectoryContents(file_paths=[], folder_paths=[])


@pytest.fixture
def unauthorized_dir_contents() -> DirectoryContents:
    return DirectoryContents()


@pytest.fixture
def mock_direct_fetch(mocker) -> AsyncMock:
    """The uncached listing ``_can_access_dir`` and ``_dir_was_not_deleted`` make."""
    return mocker.patch.object(storage_permissions, "fetch_from_storage_api")

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
uvicorn's own access line is off while the service's access records are on.
While they are off, the line is written and the service's token-redacting
filter guards it (see ``test_access_log_redaction.py``).
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from notification_common.config.common_settings import common_settings
from notification_common.rest import notification_rest_server

from app.rest.rest_server import RestServer


@pytest_asyncio.fixture
async def uvicorn_config_kwargs(mocker):
    """
    Start the REST server and return the keyword arguments it builds its
    uvicorn config with; takes whether access records are on.

    The config is recorded, never built: building a real ``uvicorn.Config``
    configures uvicorn's process-wide loggers, which would leak into other
    tests. The server is handed a stand-in and never serves.
    """
    recorded = []

    def _record(*_args, **kwargs):
        recorded.append(kwargs)
        return SimpleNamespace(**kwargs)

    mocker.patch.object(notification_rest_server.uvicorn, "Config", _record)
    mocker.patch.object(
        notification_rest_server._NoSignalUvicornServer, "serve", AsyncMock()
    )

    async def _run(access_log_enabled: bool) -> dict:
        mocker.patch.object(common_settings, "access_log_enabled", access_log_enabled)
        shutdown = asyncio.Event()
        shutdown.set()
        await RestServer.start_server(shutdown)
        [kwargs] = recorded
        return kwargs

    return _run


@pytest.mark.asyncio
class TestUvicornAccessLine:
    """uvicorn's text access line is off while the access records are on."""

    async def test_is_off_while_access_records_are_on(self, uvicorn_config_kwargs):
        kwargs = await uvicorn_config_kwargs(True)

        assert kwargs["access_log"] is False

    async def test_is_on_while_access_records_are_off(self, uvicorn_config_kwargs):
        kwargs = await uvicorn_config_kwargs(False)

        assert kwargs["access_log"] is True

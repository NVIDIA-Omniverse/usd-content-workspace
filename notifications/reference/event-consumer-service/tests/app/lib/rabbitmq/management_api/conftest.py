# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The reader's patched settings and recorded retry pause, autouse for every
module of the package, and the ``FakeSession`` installers the tests share.
"""

import pytest
from notification_common.http_client.http_client import http_client
from pydantic import SecretStr

from app.config import settings as settings_module
from app.lib.rabbitmq import management_api
from tests.app.lib.rabbitmq.management_api.fakes import (
    AMQP_URI,
    FakeSession,
    MANAGEMENT_PASSWORD,
    MANAGEMENT_URL,
    MANAGEMENT_USERNAME,
)


@pytest.fixture(autouse=True)
def management_settings(mocker):
    """The management API settings and AMQP URI the reader reads."""
    live = settings_module.settings
    mocker.patch.object(live, "rabbitmq_management_url", MANAGEMENT_URL)
    mocker.patch.object(live, "rabbitmq_management_username", MANAGEMENT_USERNAME)
    mocker.patch.object(
        live, "rabbitmq_management_password", SecretStr(MANAGEMENT_PASSWORD)
    )
    mocker.patch.object(live, "rabbitmq_uri", AMQP_URI)
    return live


@pytest.fixture(autouse=True)
def retry_pause(mocker):
    """The pause between attempts, recorded rather than slept."""
    return mocker.patch.object(
        management_api._get_bindings.retry, "sleep", new_callable=mocker.AsyncMock
    )


@pytest.fixture
def session(mocker):
    """Install a ``FakeSession`` scripted with the given outcomes."""

    def _install(*outcomes):
        fake = FakeSession(*outcomes)
        mocker.patch.object(http_client, "session", fake)
        return fake

    return _install


@pytest.fixture
def dedicated_session(mocker):
    """Install a ``FakeSession`` as the background checks' own session."""

    def _install(*outcomes):
        fake = FakeSession(*outcomes)
        mocker.patch.object(management_api, "get_session", return_value=fake)
        return fake

    return _install

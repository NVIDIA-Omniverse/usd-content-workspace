# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The clock, reporter, log-line and grant-check stand-ins the denial tests share."""

import asyncio
import logging

import pytest
from notification_common.config.common_settings import common_settings

from app.lib.permissions import permissions
from app.lib.rabbitmq import durable_denials
from app.lib.rabbitmq.durable_denials import DurableDenialReporter, GrantCheckDedup
from tests.app.lib.rabbitmq.durable_denials.samples import (
    DENIAL_LINE_PREFIX,
    FakeClock,
    GRANT_GAP_LINE_PREFIX,
    PRINCIPAL,
    QUEUE_ID,
)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def metrics(mocker):
    return mocker.patch.object(
        durable_denials, "durable_authorization_metrics", autospec=True
    )


@pytest.fixture
def reporter(clock, metrics):
    return DurableDenialReporter(QUEUE_ID, PRINCIPAL, clock=clock)


@pytest.fixture
def logs(caplog):
    with caplog.at_level(logging.DEBUG, logger=durable_denials.logger.name):
        yield caplog


@pytest.fixture
def denial_lines(logs):
    """The refusal lines logged so far, in order."""

    def _lines():
        return [r for r in logs.records if r.msg.startswith(DENIAL_LINE_PREFIX)]

    return _lines


@pytest.fixture
def grant_gap_lines(logs):
    """The connect-time grant gap lines logged so far, in order."""

    def _lines():
        return [r for r in logs.records if r.msg.startswith(GRANT_GAP_LINE_PREFIX)]

    return _lines


@pytest.fixture
def permissions_on(mocker):
    mocker.patch.object(common_settings, "permissions_enabled", True)


@pytest.fixture
def dedup(mocker, clock):
    """A fresh pod record of started checks, so no claim leaks between tests."""
    fresh = GrantCheckDedup(clock=clock)
    mocker.patch.object(durable_denials, "grant_check_dedup", fresh)
    return fresh


@pytest.fixture
def can(mocker):
    """``permissions_client.can``, holding every grant unless a test says not."""
    return mocker.patch.object(permissions.permissions_client, "can", return_value=True)


@pytest.fixture
def lacking(can):
    """
    Make the principal lack exactly the given actions. The answer suspends
    once, as a call to the permission service does, so concurrent checks
    really interleave.
    """

    def _lacking(*actions):
        async def _can(action, *_args, **_kwargs):
            await asyncio.sleep(0)
            return action not in actions

        can.side_effect = _can

    return _lacking


@pytest.fixture
def bindings(mocker):
    return mocker.patch.object(
        durable_denials,
        "read_queue_binding_keys",
        autospec=True,
        return_value=frozenset(),
    )

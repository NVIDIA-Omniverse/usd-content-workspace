# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures every module of the queue policy applier's tests shares.

``policy_env`` and ``instant_retries`` are autouse, so every test in this
package runs with the chart's stock environment and no retry backoff.
"""

from __future__ import annotations

import logging

import pytest
import tenacity

from public_scripts import apply_queue_policy
from tests.public_scripts.apply_queue_policy.fake_broker import (
    DEAD_LETTER_ENV,
    DEFAULT_ENV,
    FakeBroker,
    OMITTED_ENV,
)


@pytest.fixture(autouse=True)
def policy_env(monkeypatch):
    """The chart-supplied environment, isolated from whatever the shell has."""
    for name, value in DEFAULT_ENV.items():
        monkeypatch.setenv(name, value)
    for name in OMITTED_ENV:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def dead_letter_env(policy_env):
    """Add the dead-letter-queue rows of the chart's stock render."""
    for name, value in DEAD_LETTER_ENV.items():
        policy_env.setenv(name, value)
    return policy_env


@pytest.fixture(autouse=True)
def instant_retries(mocker):
    """Keep tenacity's real retry policy but drop the backoff sleeps."""
    mocker.patch.object(apply_queue_policy._request.retry, "wait", tenacity.wait_none())


@pytest.fixture
def broker(mocker):
    """Install a fake management API and hand the fake back to the test."""

    def _install(**kwargs) -> FakeBroker:
        fake = FakeBroker(**kwargs)
        mocker.patch.object(apply_queue_policy, "_pool_manager", return_value=fake)
        return fake

    return _install


@pytest.fixture
def module_logs(caplog):
    """Records the apply module logs at INFO and above."""
    with caplog.at_level(logging.INFO, logger="apply_queue_policy"):
        yield caplog
